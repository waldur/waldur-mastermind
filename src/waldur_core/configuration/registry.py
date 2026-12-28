"""The settings Waldur can change at runtime, and their defaults.

``waldur_core.server.base_settings`` assembles them under their ``CONSTANCE_*``
names from the typed groups of the apps (``waldur_core.configuration.groups``), with
the sections of ``waldur_core.server.constance_settings``. They are read from ``django.conf.settings`` on
every call: deployments and test settings modules adjust ``CONSTANCE_CONFIG``
after it is imported.

Each ``CONSTANCE_CONFIG`` entry is ``(default, help_text[, field_type])``, where
``field_type`` is a Python type or a name from ``CONSTANCE_ADDITIONAL_FIELDS``.
``CONFIGURATION_RULES`` holds the ``SettingRule`` of each setting of a typed group.
"""

from django.conf import settings

SECRET_FIELD_TYPE = "secret_field"
CHOICE_FIELD_TYPE = "choice_field"
MULTIPLE_CHOICE_FIELD_TYPE = "multiple_choice_field"
LIST_FIELD_TYPE = "list_field"
DICT_FIELD_TYPE = "dict_field"
JSON_LIST_FIELD_TYPE = "json_list_field"

# Settings Waldur changes itself while it runs. A deployment file may give them
# a first value, but never re-applies or locks them: it would put back a value
# Waldur has since replaced, such as a rotated refresh token.
RUNTIME_SETTINGS = frozenset(
    {
        "REMOTE_EDUTEAMS_REFRESH_TOKEN",
        "TELEMETRY_DEPLOYMENT_ID",
    }
)


def definitions():
    return settings.CONSTANCE_CONFIG


def additional_fields():
    return settings.CONSTANCE_ADDITIONAL_FIELDS


def fieldsets():
    return settings.CONSTANCE_CONFIG_FIELDSETS


def choices():
    return getattr(settings, "CONSTANCE_CONFIG_CHOICES", {}) or {}


def rules():
    return getattr(settings, "CONFIGURATION_RULES", {}) or {}


def has(key):
    return key in settings.CONSTANCE_CONFIG


def default(key):
    return settings.CONSTANCE_CONFIG[key][0]


def help_text(key):
    return settings.CONSTANCE_CONFIG[key][1]


def field_type(key):
    """The declared type: a Python type, a field name, or None if undeclared."""
    definition = settings.CONSTANCE_CONFIG[key]
    if len(definition) > 2:
        return definition[2]
    return None


def is_secret(key):
    return field_type(key) == SECRET_FIELD_TYPE


def secret_keys():
    return frozenset(key for key in settings.CONSTANCE_CONFIG if is_secret(key))
