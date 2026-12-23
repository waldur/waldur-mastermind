# Django test settings for Waldur Core.
from pathlib import Path
from typing import Any, cast

from waldur_core.server.base_settings import *  # noqa

SECRET_KEY = "test-key"

DEBUG = True

MEDIA_ROOT = "/tmp/"  # noqa: S108

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "unique-snowflake",
    }
}

ROOT_URLCONF = "waldur_core.server.urls"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "waldur",
    }
}

ALLOWED_HOSTS = ["localhost"]

CELERY_BROKER_URL = "sqla+sqlite:///:memory:"
CELERY_RESULT_BACKEND = "db+sqlite:///:memory:"

# Keep the base engine's options (builtins such as datetime_tz included) and
# drop only the database loader: the docs commands run without a database.
TEMPLATES = [
    {
        **TEMPLATES[0],  # noqa: F405
        "DIRS": [Path(__file__).resolve().parent.parent / "templates"],
        "OPTIONS": {
            **cast(dict[str, Any], TEMPLATES[0]["OPTIONS"]),  # noqa: F405
            "loaders": (
                "django.template.loaders.filesystem.Loader",
                "django.template.loaders.app_directories.Loader",
            ),
        },
    },
]
