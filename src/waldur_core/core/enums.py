from django.db import models
from django.utils.translation import gettext_lazy as _


class Genders(models.TextChoices):
    MALE = "male", _("Male")
    FEMALE = "female", _("Female")
    UNKNOWN = "unknown", _("Unknown")


class ProviderChoices(models.TextChoices):
    TARA = "tara", "TARA"
    EDUTEAMS = "eduteams", "eduTEAMS"
    REMOTE_EDUTEAMS = "remote-eduteams", "Remote eduTEAMS"
    KEYCLOAK = "keycloak", "Keycloak"


# The providers a user signs in with and is registered under. REMOTE_EDUTEAMS
# is not one: the users it finds are registered as EDUTEAMS.
LOGIN_PROVIDERS: tuple[str, ...] = (
    ProviderChoices.TARA,
    ProviderChoices.EDUTEAMS,
    ProviderChoices.KEYCLOAK,
)


class ServiceAccessModes(models.TextChoices):
    """How an applicant reaches services. Governs navigation and entry points only;
    the API keeps serving everything in every mode."""

    CALLS_ONLY = "calls", "Calls only"
    MARKETPLACE_ONLY = "marketplace", "Marketplace only"
    BOTH = "both", "Marketplace and calls"


class IdentityDeactivationPolicies(models.TextChoices):
    """When a user whom identity sources vouch for is deactivated."""

    ALL_ISDS_REMOVED = "all_isds_removed", "All ISDs removed"
    ANY_ISD_REMOVED = "any_isd_removed", "Any ISD removal"


class FindingSeverities(models.TextChoices):
    """How serious a finding of a check is, most serious first.

    Shared by the role hygiene, call workflow and DR plan checks, which sort
    their findings in this order.
    """

    ERROR = "error", "Error"
    WARNING = "warning", "Warning"
    INFO = "info", "Info"


class TableGrowthPeriods(models.TextChoices):
    """The period a database table's growth is measured over."""

    WEEKLY = "weekly", "Weekly"
    MONTHLY = "monthly", "Monthly"


class CoreStates(models.IntegerChoices):
    CREATION_SCHEDULED = 5, "CREATION_SCHEDULED"
    CREATING = 6, "CREATING"
    UPDATE_SCHEDULED = 1, "UPDATE_SCHEDULED"
    UPDATING = 2, "UPDATING"
    DELETION_SCHEDULED = 7, "DELETION_SCHEDULED"
    DELETING = 8, "DELETING"
    OK = 3, "OK"
    ERRED = 4, "ERRED"


class ReviewStates(models.IntegerChoices):
    DRAFT = 1, "draft"
    PENDING = 2, "pending"
    APPROVED = 3, "approved"
    REJECTED = 4, "rejected"
    CANCELED = 5, "canceled"


class ReauthenticationAction(models.TextChoices):
    """Account changes, and reveals of secrets that work outside Waldur, that
    need fresh proof of who is making them.

    Holding the API token is not that proof: every sign-in returns the same
    key, so a stolen copy is indistinguishable from the user's own.
    """

    TOKEN_LIFETIME = "token_lifetime", "Change the API token lifetime"
    CHANGE_EMAIL = "change_email", "Change the email address"
    REGISTER_PASSKEY = "register_passkey", "Register a passkey"
    REVOKE_PASSKEY = "revoke_passkey", "Revoke a passkey"
    CREATE_PERSONAL_ACCESS_TOKEN = (
        "create_personal_access_token",
        "Create or rotate a personal access token",
    )
    CHANGE_PASSWORD = "change_password", "Set a user's password"
    WIDEN_PERSONAL_ACCESS_TOKEN_NETWORKS = (
        "widen_personal_access_token_networks",
        "Widen the networks a personal access token works from",
    )
    REVEAL_API_KEY = "reveal_api_key", "Reveal a resource API key"
    REVEAL_INITIAL_PASSWORD = (
        "reveal_initial_password",
        "Reveal an initial password",
    )


class ReauthenticationMethod(models.TextChoices):
    """How a user proves again that they can sign in."""

    PASSWORD = "password", "Password"
    PASSKEY = "passkey", "Passkey"


class LoginFailureCode(models.TextChoices):
    """Why a SAML2 or OIDC sign-in failed, as the login-failed page is told.

    The backend redirects a failed browser sign-in to the frontend's
    ``login_failed/?code=<code>``. The code is the only thing the URL carries:
    the page shows its own text for each code, so nobody can make the portal
    show text of their choosing by crafting a link. Detail from the identity
    provider or the validation that failed goes to the failed-login event and
    the logs instead.

    An unknown or missing code must be shown as a generic failure. Codes are
    only ever added, never renamed.

    - ``saml2_denied``: the SAML2 identity provider denied the request.
    - ``saml2_invalid_response``: the SAML2 response could not be parsed or
      verified.
    - ``saml2_empty_response``: the SAML2 response could not be matched to a
      request (it parsed to nothing).
    - ``saml2_no_assertion``: the SAML2 response carried no assertion.
    - ``saml2_rejected``: the SAML2 attributes failed validation while the user
      was being signed in or created.
    - ``saml2_failed``: SAML2 authentication found or created no user.
    - ``oidc_invalid_state``: the OIDC sign-in expired or was already used.
    - ``oidc_blocked``: the user may not sign in through OIDC; the page shows
      the configured ``OIDC_BLOCKED_LOGIN_RESPONSE_MESSAGE``.
    - ``oidc_uninvited``: the user has no account and may not get one without
      an invitation; the page shows the configured
      ``OIDC_BLOCK_CREATION_OF_UNINVITED_USERS_RESPONSE_MESSAGE``.
    - ``oidc_email_missing``: account creation needs an email, and the
      identity provider sent none.
    - ``oidc_email_not_trusted``: the email the identity provider sent belongs
      to accounts whose users set it themselves, so it cannot sign them in.
    - ``oidc_token_too_long``: the identity provider's access token, which the
      deployment passes on to the frontend, does not fit in a request header.
    """

    SAML2_DENIED = "saml2_denied"
    SAML2_INVALID_RESPONSE = "saml2_invalid_response"
    SAML2_EMPTY_RESPONSE = "saml2_empty_response"
    SAML2_NO_ASSERTION = "saml2_no_assertion"
    SAML2_REJECTED = "saml2_rejected"
    SAML2_FAILED = "saml2_failed"
    OIDC_INVALID_STATE = "oidc_invalid_state"
    OIDC_BLOCKED = "oidc_blocked"
    OIDC_UNINVITED = "oidc_uninvited"
    OIDC_EMAIL_MISSING = "oidc_email_missing"
    OIDC_EMAIL_NOT_TRUSTED = "oidc_email_not_trusted"
    OIDC_TOKEN_TOO_LONG = "oidc_token_too_long"


class LogoutFailureCode(models.TextChoices):
    """Why a SAML2 logout failed, as the logout-failed page is told.

    The backend redirects to the frontend's ``logout_failed/?code=<code>``,
    and the page shows its own text for each code, for the same reason as
    ``LoginFailureCode``: a crafted link must not make the portal show text of
    someone else's choosing. Detail goes to the logs.

    An unknown or missing code must be shown as a generic failure. Codes are
    only ever added, never renamed.

    - ``saml2_logout_failed``: the logout could not be started, because the
      session has no SAML2 identity or the browser is still signed in to the
      portal.
    - ``saml2_not_logged_in``: the session is not signed in to any identity
      provider that the logout could be sent to.
    - ``saml2_logout_wrong_session``: an identity provider asked to log out a
      session other than this one, so the request was not answered.
    - ``saml2_logout_invalid``: the logout message could not be processed.
    """

    SAML2_LOGOUT_FAILED = "saml2_logout_failed"
    SAML2_NOT_LOGGED_IN = "saml2_not_logged_in"
    SAML2_LOGOUT_WRONG_SESSION = "saml2_logout_wrong_session"
    SAML2_LOGOUT_INVALID = "saml2_logout_invalid"


class UserAttributes(models.TextChoices):
    """The user profile fields a deployment can switch on, require or share."""

    USERNAME = "username", "Username"
    REGISTRATION_METHOD = "registration_method", "Registration method"
    FIRST_NAME = "first_name", "First name"
    LAST_NAME = "last_name", "Last name"
    FULL_NAME = "full_name", "Full name"
    EMAIL = "email", "Email"
    PHONE_NUMBER = "phone_number", "Phone number"
    ORGANIZATION = "organization", "Organization"
    JOB_TITLE = "job_title", "Job title"
    AFFILIATIONS = "affiliations", "Affiliations"
    GENDER = "gender", "Gender"
    PERSONAL_TITLE = "personal_title", "Personal title"
    BIRTH_DATE = "birth_date", "Birth date"
    PLACE_OF_BIRTH = "place_of_birth", "Place of birth"
    ADDRESS = "address", "Address"
    COUNTRY_OF_RESIDENCE = "country_of_residence", "Country of residence"
    NATIONALITY = "nationality", "Nationality"
    NATIONALITIES = "nationalities", "Nationalities"
    ORGANIZATION_COUNTRY = "organization_country", "Organization country"
    ORGANIZATION_TYPE = "organization_type", "Organization type"
    ORGANIZATION_REGISTRY_CODE = (
        "organization_registry_code",
        "Organization registry code",
    )
    ORGANIZATION_VAT_CODE = "organization_vat_code", "Organization VAT code"
    ORGANIZATION_ADDRESS = "organization_address", "Organization address"
    EDUPERSON_ASSURANCE = "eduperson_assurance", "Eduperson assurance"
    CIVIL_NUMBER = "civil_number", "Civil number"
    IDENTITY_SOURCE = "identity_source", "Identity source"
    ACTIVE_ISDS = "active_isds", "Active identity sources"
    UID_NUMBER = "uid_number", "UID number"
    PRIMARY_GID = "primary_gid", "Primary GID"


class ReportingScreens(models.TextChoices):
    """The reports in the reporting section of HomePort."""

    # Resources
    RESOURCE_USAGE = "resource-usage", "Resources: Usage"
    USER_USAGE = "user-usage", "Resources: Usage by user"
    QUOTAS = "quotas", "Resources: Quotas"
    USAGE_MONITORING = "usage-monitoring", "Resources: Usage monitoring"
    USAGE_TRENDS = "usage-trends", "Resources: Usage trends"
    ORGANIZATION_SUMMARY = "organization-summary", "Resources: Organization summary"
    PROJECT_DETAIL = "project-detail", "Resources: Project detail"
    RESOURCES_GEOGRAPHY = "resources-geography", "Resources: Geographic distribution"
    PROJECT_CLASSIFICATION = (
        "project-classification",
        "Resources: Project classification",
    )
    USAGE_BY_CUSTOMER = "usage-by-customer", "Resources: Usage by customer"
    USAGE_BY_ORG_TYPE = "usage-by-org-type", "Resources: Usage by organization type"
    USAGE_BY_CREATOR = "usage-by-creator", "Resources: Usage by creator"
    PROJECTS_BY_AFFILIATED_ORGANIZATION = (
        "projects-by-affiliated-organization",
        "Resources: Projects by affiliated organization",
    )
    # Proposals
    CALL_REPORTS = "call-reports", "Proposals: Call reports"
    # Provider
    CAPACITY = "capacity", "Provider: Capacity"
    PROVIDER_OVERVIEW = "provider-overview", "Provider: Provider overview"
    PROVIDER_REVENUE = "provider-revenue", "Provider: Provider revenue"
    PROVIDER_ORDERS = "provider-orders", "Provider: Provider orders"
    PROVIDER_RESOURCES = "provider-resources", "Provider: Provider resources"
    PROVIDER_CUSTOMERS = "provider-customers", "Provider: Provider customers"
    PROVIDER_OFFERINGS = "provider-offerings", "Provider: Provider offerings"
    OPENSTACK_INSTANCES = "openstack-instances", "Provider: OpenStack instances"
    OFFERING_USAGE = "offering-usage", "Provider: Offering component usage"
    # Users
    USER_ANALYTICS = "user-analytics", "Users: Analytics"
    USER_DEMOGRAPHICS = "user-demographics", "Users: Demographics"
    USER_ORGANIZATIONS = "user-organizations", "Users: Organizations"
    USER_AFFILIATIONS = "user-affiliations", "Users: Affiliations"
    USER_ROLES = "user-roles", "Users: Role distribution"
    # Financial
    GROWTH = "growth", "Financial: Growth"
    REVENUE = "revenue", "Financial: Monthly revenue"
    PRICELIST = "pricelist", "Financial: Pricelist"
    ORDERS = "orders", "Financial: Orders"
    OFFERING_COSTS = "offering-costs", "Financial: Offering costs"
    # Operations
    MAINTENANCE_OVERVIEW = "maintenance-overview", "Operations: Maintenance overview"
    PROVISIONING_STATS = "provisioning-stats", "Operations: Provisioning statistics"


class SidebarStyles(models.TextChoices):
    """How HomePort draws its sidebar."""

    PRIMARY = "primary", "Primary"
    ACCENT = "accent", "Dark primary"
    ACCENT_LIGHT = "accent-light", "Light primary"
    DARK = "dark", "Dark"
    LIGHT = "light", "Light"
    AUTO = "auto", "Match theme"


class FontFamilies(models.TextChoices):
    """The fonts HomePort ships."""

    INTER = "Inter", "Inter"
    MAVEN_PRO = "Maven Pro", "Maven Pro"


class LoginPageLayouts(models.TextChoices):
    """How HomePort lays out the login page."""

    SPLIT_SCREEN = "split-screen", "Split-screen"
    CENTERED_CARD = "centered-card", "Centered-card"
    MINIMAL = "minimal", "Minimal"
    FULL_HERO = "full-hero", "Full-hero"
    GRADIENT = "gradient", "Gradient"
    STACKED = "stacked", "Stacked"
    RIGHT_SPLIT = "right-split", "Right-split"
    GLASSMORPHISM = "glassmorphism", "Glassmorphism"
    NEUMORPHISM = "neumorphism", "Neumorphism"
    ANIMATED_GRADIENT = "animated-gradient", "Animated-gradient"
    VIDEO_BACKGROUND = "video-background", "Video-background"
    BOTTOM_SHEET = "bottom-sheet", "Bottom-sheet"
    TABBED = "tabbed", "Tabbed"
    WIZARD = "wizard", "Wizard"
    STATS = "stats", "Stats"
    NEWS = "news", "News"
    CAROUSEL = "carousel", "Carousel"
    LOGO_WATERMARK = "logo-watermark", "Logo-watermark"
    BRAND_PATTERN = "brand-pattern", "Brand-pattern"
    DUOTONE = "duotone", "Duotone"
    DIAGONAL = "diagonal", "Diagonal"
    TIME_BASED = "time-based", "Time-based"
    SEASONAL = "seasonal", "Seasonal"
    WEATHER = "weather", "Weather"
    CHRISTMAS = "christmas", "Christmas"


class FeatureScopes(models.TextChoices):
    """Who a feature flag is set for.

    A deployment-scoped flag has one value for the whole portal. A user-scoped
    flag may also be turned on for selected users by FeatureRule
    (waldur_core.users): only a flag whose effect is the signed-in user's own
    view qualifies. Flags that are shown to anonymous visitors, change what the
    whole deployment is, or change what other people see stay deployment-scoped.
    """

    DEPLOYMENT = "deployment"
    USER = "user"
