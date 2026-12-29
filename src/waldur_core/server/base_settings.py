"""
Django base settings for Waldur Core.
"""

import copy
import importlib.util
import locale

# Build paths inside the project like this: os.path.join(BASE_DIR, ...)
import os
from datetime import timedelta

from django.utils.csp import CSP

from waldur_core.configuration.groups import assemble, declared_in
from waldur_core.core import WaldurExtension
from waldur_core.core import settings_groups as core_groups
from waldur_core.core.metadata import WaldurConfiguration
from waldur_core.logging import settings_groups as logging_groups
from waldur_core.onboarding import settings_groups as onboarding_groups
from waldur_core.os_notifications import settings_groups as os_notifications_groups
from waldur_core.permissions import settings_groups as permissions_groups
from waldur_core.server.admin.settings import *
from waldur_core.server.celery_settings import *
from waldur_core.server.constance_settings import *
from waldur_core.server.openapi_settings import *
from waldur_core.structure import settings_groups as structure_groups
from waldur_core.user_actions import settings_groups as user_actions_groups
from waldur_core.users import settings_groups as users_groups

encoding = locale.getpreferredencoding()
if encoding.lower() != "utf-8":
    raise Exception(
        f"""Your system's preferred encoding is `{encoding}`, but Waldur requires `UTF-8`.
Fix it by setting the LC_* and LANG environment settings. Example:
LC_ALL=en_US.UTF-8 LANG=en_US.UTF-8
"""
    )

ADMINS = ()

BASE_DIR = os.path.abspath(
    os.path.join(os.path.join(os.path.dirname(os.path.dirname(__file__)), ".."), "..")
)

DEBUG = False

MEDIA_ROOT = "/media_root/"

MEDIA_URL = "/media/"

ALLOWED_HOSTS = []

# Application definition
INSTALLED_APPS = (
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.humanize",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "waldur_core.landing",
    "waldur_core.core",
    "waldur_core.configuration",
    "waldur_core.permissions",
    "waldur_core.quotas",
    "waldur_core.structure",
    "waldur_core.onboarding",
    "waldur_core.users",
    "waldur_core.media",
    "waldur_core.logging",
    "waldur_core.checklist",
    "waldur_core.user_actions",
    "waldur_core.changelog",
    "waldur_core.passkeys",
    "waldur_core.os_notifications",
    "rest_framework",
    "rest_framework.authtoken",
    "django_filters",
    "axes",
    "django_structlog",
    "django_fsm",
    "reversion",
    "modeltranslation",
    "health_check",
    "health_check.db",
    "health_check.cache",
    "health_check.storage",
    "health_check.contrib.migrations",
    # Note: We use waldur_core.core.health_checks.CeleryWorkersHealthCheck instead of
    # health_check.contrib.celery_ping for better performance (connection pooling + targeted pings)
    "netfields",
    "drf_spectacular",
)
INSTALLED_APPS += ADMIN_INSTALLED_APPS  # noqa: F405

# Paths any origin may call without credentials: the call token API that
# Matrix clients on other origins (Element Web) use, and the OAuth server that
# browser-based MCP clients use. See cors_middleware.
PUBLIC_CORS_PATH_PREFIXES = (
    "/api/matrix/livekit/",
    "/.well-known/oauth-authorization-server",
    "/oauth/",
)

# Sent on every response that sets no policy of its own: API responses load
# and run nothing, so one a browser renders as a page cannot run script, be
# framed or post a form. The HTML pages mastermind renders itself get
# middleware.HTML_PAGE_CSP instead.
SECURE_CSP = {
    "default-src": [CSP.NONE],
    "base-uri": [CSP.NONE],
    "form-action": [CSP.NONE],
    "frame-ancestors": [CSP.NONE],
}

MIDDLEWARE = (
    # Outermost, so that it sees the final response of every view and middleware.
    "waldur_core.server.middleware.head_response_body_removal",
    # First, so that the responses of the middleware below it carry a policy
    # too: static files and CORS preflights.
    "django.middleware.csp.ContentSecurityPolicyMiddleware",
    "waldur_core.server.middleware.html_content_security_policy",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "waldur_core.server.middleware.cors_middleware",
    "waldur_mastermind.demo_presets.middleware.demo_preset_reset_middleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "waldur_core.logging.middleware.CaptureEventContextMiddleware",
    "django_structlog.middlewares.RequestMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "waldur_core.server.middleware.ImpersonationMiddleware",
    "axes.middleware.AxesMiddleware",
)

REST_FRAMEWORK = {
    "TEST_REQUEST_DEFAULT_FORMAT": "json",
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "waldur_core.core.authentication.ImpersonationAuthentication",
        "waldur_core.core.authentication.SessionAuthentication",
        "waldur_core.core.authentication.PATAuthentication",
        "waldur_core.core.authentication.OIDCAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": ("rest_framework.permissions.IsAuthenticated",),
    "DEFAULT_PARSER_CLASSES": [
        "waldur_core.core.parsers.WaldurJSONParser",
        "rest_framework.parsers.FormParser",
        "rest_framework.parsers.MultiPartParser",
    ],
    "DEFAULT_FILTER_BACKENDS": ("django_filters.rest_framework.DjangoFilterBackend",),
    "DEFAULT_RENDERER_CLASSES": (
        "waldur_core.core.renderers.WaldurJSONRenderer",
        "waldur_core.core.renderers.BrowsableAPIRenderer",
    ),
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.ScopedRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "oauth": "10/s",
        # api-auth/default/init/. The probe runs on every anonymous landing on
        # the portal root and writes nothing, so it is budgeted for a lecture
        # hall arriving behind one NAT at once; the navigation is a sign-in
        # attempt and does write session state. Both are per client address.
        "oauth_probe": "120/s",
        "oauth_default": "60/s",
        "token_exchange": "60/min",
        # Each call sends a Mobile ID signing prompt to a phone. Budgeted for a
        # class signing in behind one NAT, per client address.
        "valimo": "30/min",
        # Each call may email ONBOARDING_NOTIFICATION_EMAILS. Leaves room for
        # resubmitting after a failed document upload, per user.
        "onboarding_justification": "10/hour",
        "matrix_credentials": "1000/hour",
        # Each call replaces the user's Matrix password.
        "matrix_password": "30/hour",
        # Chat mail unsubscribe links: no sign-in, so per client address. Mail
        # providers' one-click POSTs come one per mail from a few shared
        # addresses and are not retried after a 429. The token is an HMAC
        # checked before any database read, so this only bounds load.
        "matrix_email_unsubscribe": "600/min",
        # Each call replays a call's workflow on a synthetic proposal inside a
        # transaction that is rolled back.
        "workflow_dry_run": "30/min",
        # A public DR status link, per client address: a regulator's page
        # polls it, a token guesser should not get far.
        "dr_status": "60/min",
        # Each call describes and checks a call's workflow and renders a PDF.
        "workflow_report": "20/min",
        # Each call reads a whole proposal and renders it as a PDF.
        "proposal_pdf": "20/min",
        # Each call creates a call and its whole workflow in one transaction.
        "call_import": "20/min",
        # Each call stores a feedback report, maybe with a re-encoded screenshot.
        "feedback_report": "30/hour",
        # Each call is a homeserver login on a new device. The drawer calls it on
        # connect and when a token refresh is rejected, a few times an hour.
        "matrix_session": "120/hour",
        "matrix_crypto": "30/hour",
        # Each call reads the recovery key and checks it on the homeserver.
        "matrix_recovery_key": "30/hour",
        # History export downloads, per user: each is decrypted on the fly,
        # and an export can be hundreds of megabytes.
        "matrix_export_download": "120/hour",
        # The call token API Matrix clients use, unauthenticated: per client
        # address. A join takes one or two requests (Element Call falls back
        # from /get_token to /sfu/get), so this allows a building behind one
        # NAT to join calls, while capping homeserver lookups from one source.
        "matrix_livekit_token": "600/hour",
        # The same API per Matrix user, once their OpenID token checks out:
        # each request may create a LiveKit room, from any address.
        "matrix_livekit_token_user": "120/hour",
        # The appservice endpoints, per client address, for calls without the
        # homeserver token: the homeserver itself is not limited.
        "matrix_webhook": "10000/hour",
        # New MCP OAuth clients per client address, by DCR or CIMD. Each one is
        # a saved client, and with CIMD an outbound fetch too. Hosted clients
        # register from shared addresses, so this leaves room for many users.
        "mcp_client_registration": "60/hour",
        # Passkey ceremonies. Sign-in is anonymous and unauthenticated, so it
        # is the tighter of the two. Deliberately not wired into django-axes:
        # a counter shared with password login would let an attacker lock a
        # user out of password auth simply by grinding assertions.
        "passkey_signin": "30/min",
        "passkey_registration": "20/min",
        # Browsers post their push subscription again on every app load.
        "os_notification_subscription": "30/min",
        # Re-authentication before account changes, per user. Wrong passwords
        # also count toward the login lockout; this bounds the grants and
        # ceremonies a token holder can create.
        "reauthentication": "30/min",
        # Guards the staff-only mail diagnostics: the probe opens a socket to a
        # third-party relay and the test send delivers a real message, so both
        # are cheap to abuse and rare in legitimate use.
        "email_diagnostics": "20/hour",
        # Custom metric ingestion, native and OTLP together, per reporting
        # user. A guard against a runaway reporter, not a storage budget: a
        # request carries up to METRICS_MAX_POINTS_PER_REQUEST points, and a
        # collector or site agent batching every minute stays far below this.
        "metrics_ingest": "600/min",
        # Table and chart PDF exports, per user. Each renders in a child
        # process for up to a second or so; people export a handful at a time.
        "export_pdf": "20/min",
        # The order pull endpoint another Waldur calls, unauthenticated, when an
        # order it created here changes, per client address. Each call queues a
        # pull of the order from that Waldur; orders are also pulled
        # periodically, so a dropped call only delays an update.
        "remote_order_pull": "120/min",
    },
    "DEFAULT_PAGINATION_CLASS": "waldur_core.core.pagination.LinkHeaderPagination",
    "DEFAULT_SCHEMA_CLASS": "waldur_core.core.openapi_inspector.WaldurOpenApiInspector",
    "PAGE_SIZE": 10,
    "EXCEPTION_HANDLER": "waldur_core.core.views.exception_handler",
    # Return native `Date` and `Time` objects in `serializer.data`
    "DATETIME_FORMAT": None,
    "DATE_FORMAT": None,
    "TIME_FORMAT": None,
    "ORDERING_PARAM": "o",
}

AUTHENTICATION_BACKENDS = (
    "axes.backends.AxesStandaloneBackend",
    "django.contrib.auth.backends.ModelBackend",
    "waldur_core.core.authentication.AdminAuthenticationBackend",
)

AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

ANONYMOUS_USER_ID = None

CONTEXT_PROCESSORS = (
    "django.template.context_processors.debug",
    "django.template.context_processors.request",
    "django.contrib.auth.context_processors.auth",
    "django.contrib.messages.context_processors.messages",
    "django.template.context_processors.i18n",
    "django.template.context_processors.media",
    "django.template.context_processors.static",
    "django.template.context_processors.tz",
    "django.template.context_processors.csp",
)

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": (os.path.join(BASE_DIR, "src", "waldur_core", "templates"),),
        "OPTIONS": {
            "context_processors": CONTEXT_PROCESSORS,
            # Filters a mail template uses without {% load %}: see the module.
            "builtins": ["waldur_core.core.templatetags.waldur_dates"],
            "loaders": (
                "waldur_core.core.template_loaders.DatabaseTemplateLoader",
                "django.template.loaders.filesystem.Loader",
                "django.template.loaders.app_directories.Loader",
            ),
        },
    },
]

ROOT_URLCONF = "waldur_core.server.urls"

AUTH_USER_MODEL = "core.User"

# Session
# https://docs.djangoproject.com/en/4.2/ref/settings/#sessions
SESSION_COOKIE_AGE = 3600
SESSION_SAVE_EVERY_REQUEST = True

WSGI_APPLICATION = "waldur_core.server.wsgi.application"

TIME_ZONE = "UTC"

USE_I18N = True

USE_TZ = True

# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/4.2/howto/static-files/
STATIC_URL = "/static/"

# RabbitMQ requirements:
# rabbitmq-plugins enable rabbitmq_stomp
# rabbitmq-plugins enable rabbitmq_web_stomp (for websockets)
RABBITMQ = {
    "HOST": "localhost",
    "STOMP_PORT": 61613,
    "USER": "test",
    "PASSWORD": "test",
    "MANAGEMENT_PORT": 15672,
}

globals().update(WaldurConfiguration().dict())

# Field-level encryption at rest (see docs/resource-api-keys.md).
# FIELD_ENCRYPTION_KEY is the primary Fernet key used to encrypt/decrypt secret
# columns. It is deliberately a separate setting from SECRET_KEY: leaking Django
# settings must not, by itself, unlock encrypted DB fields.
FIELD_ENCRYPTION_KEY = os.environ.get("FIELD_ENCRYPTION_KEY", "")
# Rotating the encryption key: to replace FIELD_ENCRYPTION_KEY, set the new key
# as the primary and move the OLD key(s) here (comma-separated). New writes use
# the primary; reads still succeed against any fallback, so existing rows stay
# readable without a re-encrypt migration. Once every row has been re-written
# under the new primary, the old key can be dropped from this list.
FIELD_ENCRYPTION_KEY_FALLBACKS = [
    key
    for key in os.environ.get("FIELD_ENCRYPTION_KEY_FALLBACKS", "").split(",")
    if key
]

# Groups of runtime settings. waldur_core apps have no extension to return
# theirs, so they are listed here.
SETTINGS_GROUPS = declared_in(
    core_groups,
    logging_groups,
    onboarding_groups,
    os_notifications_groups,
    permissions_groups,
    structure_groups,
    user_actions_groups,
    users_groups,
)

for ext in WaldurExtension.get_extensions():
    INSTALLED_APPS += (ext.django_app(),)
    SETTINGS_GROUPS += ext.settings_groups()

    for key, val in ext.Settings.__dict__.items():
        if not key.startswith("_"):
            globals()[key] = val

    ext.update_settings(globals())

# The WALDUR_* dictionaries before any deployment file changes them. A copy,
# because override.conf.py edits the dictionaries in place. The system checks in
# waldur_core.core.settings_checks compare the two.
DECLARED_SETTINGS = copy.deepcopy(
    {
        name: value
        for name, value in globals().items()
        if name.startswith("WALDUR_") and isinstance(value, dict)
    }
)

# Here rather than in AppConfig.ready(): the image's settings file passes
# CONSTANCE_CONFIG to the Sentry scrubber, which must know every secret setting.
globals().update(
    assemble(
        SETTINGS_GROUPS,
        config=CONSTANCE_CONFIG,  # noqa: F405
        choices=CONSTANCE_CONFIG_CHOICES,  # noqa: F405
        fieldsets=CONSTANCE_CONFIG_FIELDSETS,  # noqa: F405
        public=PUBLIC_CONSTANCE_SETTINGS,  # noqa: F405
    )
)

# Composition-layer app loaded after all extensions so DemoPresetsConfig.ready()
# runs after marketplace, chat, invoices, proposal, and other business apps.
INSTALLED_APPS += ("waldur_mastermind.demo_presets",)

# django-linear-migrations keeps each app's latest migration in
# migrations/max_migration.txt, so two merge requests that add a migration to
# the same app conflict in git instead of leaving develop with two leaves. It is
# a development tool: installed with the dev dependency group only, so the
# runtime image neither carries nor loads it. Its system checks (dlm.E00x) run
# in CI's "Check database migrations" job.
if importlib.util.find_spec("django_linear_migrations"):
    INSTALLED_APPS += ("django_linear_migrations",)

# Lock the account, not the address: many users share an address (a campus,
# a company proxy, the ingress itself), and one user's failures must not lock
# out the others. Guessing from one address is slowed instead by a limit on
# failed password attempts per address (PASSWORD_FAILURES_PER_ADDRESS_*).
AXES_LOCKOUT_PARAMETERS = ["username"]
# The client address as the trusted proxies report it (TRUSTED_PROXY_COUNT
# entries from the right of X-Forwarded-For), else the peer, so a request is
# always counted somewhere. Axes alone would take the peer, which behind the
# ingress is the ingress for every user.
AXES_CLIENT_IP_CALLABLE = "waldur_core.core.utils.get_rate_limit_address"
# Axes warns when it does not lock addresses. That is deliberate here: an
# address is rate-limited instead (waldur_core.core.password_attempts).
SILENCED_SYSTEM_CHECKS = ["axes.W006"]
AXES_COOLOFF_TIME = timedelta(minutes=10)
AXES_FAILURE_LIMIT = 5
# By default django-axes masks username and ip_address in logs, making them useless
# for security monitoring. Override to show actual values in login failure logs.
AXES_SENSITIVE_PARAMETERS = []


STORAGES = {
    "default": {
        "BACKEND": "waldur_core.media.storage.DatabaseStorage",
    },
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage",
    },
}

import structlog

from waldur_core.logging.log import scrub_request

# Processors for stdlib loggers (foreign_pre_chain) - ExtraAdder merges record.extra
_FOREIGN_PRE_CHAIN = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.ExtraAdder(),
    scrub_request,
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.stdlib.add_logger_name,
    structlog.stdlib.add_log_level,
    structlog.stdlib.PositionalArgumentsFormatter(),
    structlog.processors.format_exc_info,
]

# Deploy-time kill switch for the daily telemetry report. It overrides the
# admin's feature toggle, so an operator can guarantee nothing leaves the
# installation before first boot (air-gapped or contractually restricted sites).
TELEMETRY_ENABLED = os.environ.get("WALDUR_TELEMETRY_ENABLED", "true").lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# Use JSON in production, readable console in development
_USE_JSON_LOGS = os.environ.get("WALDUR_DEV_LOGS", "").lower() not in (
    "1",
    "true",
    "yes",
)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "structlog_console": {
            "()": structlog.stdlib.ProcessorFormatter,
            "processor": structlog.dev.ConsoleRenderer(),
            "foreign_pre_chain": _FOREIGN_PRE_CHAIN,
        },
        "structlog_json": {
            "()": structlog.stdlib.ProcessorFormatter,
            "processor": structlog.processors.JSONRenderer(),
            "foreign_pre_chain": _FOREIGN_PRE_CHAIN,
        },
    },
    "filters": {
        "scrub_request_line": {
            "()": "waldur_core.logging.log.ScrubRequestLine",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "structlog_json" if _USE_JSON_LOGS else "structlog_console",
            # Log to stdout, not logging's stderr default. Containers are
            # collected from stdout, and this used to be set only in the
            # image's logging.conf.py, so a compose stack and a helm pod
            # disagreed about which stream carried the logs.
            "stream": "ext://sys.stdout",
        },
        "database": {
            "class": "waldur_core.logging.log.DatabaseLogHandler",
            "level": "INFO",
            "formatter": "structlog_json",
        },
    },
    "root": {
        "level": "INFO",
        "handlers": ["console", "database"],
    },
    "loggers": {
        # Override Django's DEFAULT_LOGGING to use structlog formatter.
        # Without this, DEFAULT_LOGGING creates a plain StreamHandler on
        # the "django" logger, causing duplicate unstructured output for
        # django.request and other django.* loggers.
        "django": {
            "level": "INFO",
            "handlers": ["console", "database"],
            "propagate": False,
        },
        # Django's dev server logger. DEFAULT_LOGGING gives it a
        # ServerFormatter handler producing "[timestamp] GET /..." lines.
        # Override to use structlog instead.
        "django.server": {
            "level": "INFO",
            "handlers": ["console"],
            "filters": ["scrub_request_line"],
            "propagate": False,
        },
        "django_structlog": {
            "level": "WARNING",
        },
        # django-axes logs login attempts with an "AXES:" prefix.
        # Route through structlog for consistent JSON output.
        "axes": {
            "level": "WARNING",
            "handlers": ["console"],
            "propagate": False,
        },
        # python-neutronclient emits a deprecation notice on every client
        # init ("deprecated in favor of OpenstackSDK"). We still depend on
        # it, so suppress the per-call noise until the migration lands.
        "neutronclient": {
            "level": "ERROR",
        },
        # xmlschema logs every parsed element at INFO.
        "xmlschema": {
            "propagate": False,
        },
        # Celery's import and boot machinery is chatty at INFO. Keep the
        # task-level loggers at INFO and quiet the layers underneath. These
        # carry no "handlers"/"propagate" of their own on purpose: they
        # inherit root's, so adding a root handler later reaches them too.
        "celery": {"level": "INFO"},
        "celery.app": {"level": "INFO"},
        "celery.app.autodiscover": {"level": "WARNING"},
        "celery.app.base": {"level": "WARNING"},
        "celery.bootsteps": {"level": "WARNING"},
        "celery.loaders": {"level": "WARNING"},
        "celery.utils": {"level": "WARNING"},
        "celery.utils.functional": {"level": "WARNING"},
        "celery.utils.imports": {"level": "WARNING"},
        "celery.worker": {"level": "INFO"},
    },
}

structlog.configure(
    processors=[
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.filter_by_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.PositionalArgumentsFormatter(),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
        structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
    ],
    logger_factory=structlog.stdlib.LoggerFactory(),
    cache_logger_on_first_use=True,
)

DJANGO_STRUCTLOG_CELERY_ENABLED = True

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

LANGUAGES = (
    ("en", "English"),
    ("en-gb", "English (UK)"),
    ("et", "Eesti"),
    ("lt", "Lietuvių"),
    ("lv", "Latviešu"),
    ("ru", "Русский"),
    ("it", "Italiano"),
    ("de", "Deutsch"),
    ("da", "Dansk"),
    ("sv", "Svenska"),
    ("es", "Español"),
    ("fr", "Français"),
    ("nb", "Norsk"),
    ("ar", "العربية"),
    ("cs", "Čeština"),
    ("hr", "Hrvatski"),
    ("sl", "Slovenščina"),
    ("el", "Ελληνικά"),
    ("bg", "Български"),
    ("km", "ខ្មែរ"),
    ("mk", "Македонски"),
    ("sq", "Shqip"),
)

# Disable SAML2 CSP warnings
SAML_CSP_HANDLER = ""
