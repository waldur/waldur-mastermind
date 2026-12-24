# Dynamic Settings

Waldur keeps the settings administrators change at runtime in its own settings store, `waldur_core.configuration`: changes made in the UI, the API or the Django admin take effect without restarting the application. A setting that was never changed has no stored row and reads as its default. The store replaced django-constance and keeps its setting definitions, so the names below still carry the `CONSTANCE_` prefix.

Code reads a setting through its typed group (`PatSettings.load().enabled`), or through `from waldur_core.configuration import config` (`config.SITE_NAME`) while it has none. Tests change one with `waldur_core.configuration.testing.override_config`.

## Typed groups

New settings are declared in a **settings group**: a frozen dataclass in `settings_groups.py` of the app that owns them. The settings in `constance_settings.py` move to groups app by app; a test refuses new ones there.

```python
@dataclass(frozen=True)
class PatSettings(
    SettingsGroup,
    slug="personal-access-tokens",
    fieldset="Personal Access Tokens",
    prefix="PAT_",
):
    enabled: bool = setting(default=False, public=True, help_text="...")
    max_lifetime_days: int = setting(
        default=365, min_value=1, max_value=1_000_000, help_text="..."
    )
```

- The key of a setting is the prefix and the field name in upper case: `PAT_MAX_LIFETIME_DAYS`.
- `secret=True` encrypts the stored value and hides it in API responses and in the group's `repr()`. `public=True` serves the setting to everyone in `/api/configuration/`. `choices` makes a string a selection from a list.
- `min_value` and `max_value` limit a whole number. See [Rules](#rules).
- `fieldset` is the title of the settings section. Several groups may share one. HomePort looks sections up by title, so do not change it.
- A group belongs to the lowest layer that reads it, or `tach` rejects the import.
- An extension returns its groups from `WaldurExtension.settings_groups()`. Groups of `waldur_core` apps are listed in `base_settings.py`.
- `settings_groups.py` is imported while Django settings load, so it must not import models.

`base_settings.py` builds `CONSTANCE_CONFIG`, its choices, fieldsets and public settings from the groups and from `constance_settings.py`. Startup fails if a key is declared twice or two groups share a slug.

```python
pat = PatSettings.load()  # all fields, in one query
pat.max_lifetime_days

# Both fields, or neither if one of them is locked by the deployment
PatSettings.change(
    {"enabled": True, "max_lifetime_days": 30}, source=Source.API, user=request.user
)
```

`load()` returns a snapshot: call it where the values are needed and do not keep it. Tests still use `override_config(PAT_ENABLED=True)`.

### Rules

The declared type, choices and limits are the rule of a setting. `Setting.objects.set()` applies it, so it holds for every writer: the settings API, the Django admin, `override_settings`, `PatSettings.change()` and `config.<KEY> = value`. A refused value raises `SettingRefused`, which an API endpoint returns as a 400 for that setting. `override_settings` reports the setting, skips it and applies the rest of the file.

- Only a new value is checked. A value stored before the limit was added keeps working, writing the same value again is accepted, and other settings can still be saved.
- `None`, which resets a setting to its default in Python writes (`Setting.objects.set()`, `PatSettings.change()`, `config.<KEY> = None`), is always accepted.
- Startup fails if a default breaks its own rule.
- `override_config` in tests is not checked.
- Settings that are not in a group have no rule. Those that need checks have them in `ConstanceSettingsSerializer` and `SettingsForm`; move a check to the group when its setting is converted.

A new limit can make a deployment file lose a value it has always set, so name it in the commit message, from which the changelog is written.

Images, dictionaries, lists and other types that need their own field cannot be declared in a group yet; they and the settings not converted so far are described below.

## Configuration Structure

Settings that are not in a group are defined in `src/waldur_core/server/constance_settings.py` within the `CONSTANCE_CONFIG` dictionary.

Each setting is a **3-element tuple** of basic metadata, and a separate `CONSTANCE_CONFIG_CHOICES` dictionary holds enum options:

### 1. Basic Configuration (`CONSTANCE_CONFIG`)

```python
"SETTING_KEY": (
    default_value,
    "Description of the setting.",
    "field_type"
)
```

1.  **Default Value**: The initial value (and type if field type is not specified).
2.  **Description**: A human-readable description (used for tooltips and help text).
3.  **Field Type**: A string identifying the UI component and backend validator to use.

### 2. Enum Choices (`CONSTANCE_CONFIG_CHOICES`)

To provide options for `choice_field` or `multiple_choice_field`, add an entry to `CONSTANCE_CONFIG_CHOICES`:

```python
CONSTANCE_CONFIG_CHOICES = {
    "SETTING_KEY": [
        ("value1", "Label 1"),
        ("value2", "Label 2"),
    ],
}
```

## Custom Field Types

Waldur implements several custom field types to enhance the configuration experience:

| Type | Description | Component | Options Required? |
|------|-------------|-----------|-------------------|
| `choice_field` | Single selection from a predefined list. | Select | Yes |
| `multiple_choice_field` | Multiple selection from a predefined list. | Multi-Select/Badges | Yes |
| `list_field` | Comma-separated list of strings. | Text/List | No |
| `dict_field` | JSON object (rendered with syntax highlighting). | Monaco Editor | No |
| `json_list_field` | List of JSON objects. | Monaco Editor | No |
| `html_field` | HTML content (with syntax highlighting). | Monaco Editor | No |
| `color_field` | Hex color code. | Color Picker | No |
| `image_field` | Image upload. | File Upload | No |
| `secret_field` | Sensitive data (masked in UI). | Password Input | No |
| `non_empty_field` | String that may be changed but not blanked out. | Text Input | No |

## Practical Examples

### 1. Simple String Setting
By default, if only a default value and description are provided, it is treated as a string or boolean based on the default value's type.

```python
"SITE_NAME": ("Waldur", "Human-friendly name of the Waldur deployment."),
```

### 2. Single Choice Enum
Use `choice_field` and define choices in `CONSTANCE_CONFIG_CHOICES`.

```python
SIDEBAR_STYLE_CHOICES = [
    ("primary", "Primary"),
    ("dark", "Dark"),
    ("light", "Light"),
]

# In CONSTANCE_CONFIG
"SIDEBAR_STYLE": (
    "dark",
    "Style of sidebar.",
    "choice_field",
),

# In CONSTANCE_CONFIG_CHOICES
CONSTANCE_CONFIG_CHOICES = {
    "SIDEBAR_STYLE": SIDEBAR_STYLE_CHOICES,
}
```

### 3. Multiple Choice Enum
Use `multiple_choice_field` for settings that accept a list of predefined options.

```python
USER_ATTRIBUTE_CHOICES = [
    ("username", "Username"),
    ("full_name", "Full name"),
    ("email", "Email"),
]

# In CONSTANCE_CONFIG
"DEFAULT_OFFERING_USER_ATTRIBUTES": (
    ["username", "full_name"],
    "Default user attributes exposed to service providers.",
    "multiple_choice_field",
),

# In CONSTANCE_CONFIG_CHOICES
CONSTANCE_CONFIG_CHOICES = {
    "DEFAULT_OFFERING_USER_ATTRIBUTES": USER_ATTRIBUTE_CHOICES,
}
```

### 4. Dictionary Configuration
Use `dict_field` for complex settings. In the UI, this will be rendered with a JSON editor.

```python
"CUSTOM_MESSAGE_TEMPLATES": (
    {"welcome": "Hello {name}!"},
    "Custom templates for automated messages.",
    "dict_field",
),
```

## Where a value comes from

Each stored value records who wrote it last, in `Setting.source`, with `updated_by` and `source_detail` where they apply. A setting without a row reads as its default.

| Source | Written by |
|---|---|
| `api` | A person, through `POST /api/override-settings/` or another endpoint that changes settings. `updated_by` holds them. |
| `admin` | A person, through the Django admin settings page. `updated_by` holds them. |
| `deployment` | The deployment's configuration: `override_settings` and `init_matrix_settings`, run by the Helm or Compose init job. `source_detail` holds the file or command. See below for what a deploy re-applies. |
| `cli` | An operator running a management command, such as `set_constance_image`, `set_login_logo_language` or `import_structure`. |
| `application` | Waldur itself, with no person acting, such as a refreshed eduTEAMS token or the telemetry deployment ID. |
| `migration` | A data migration, such as the copy out of django-constance in `configuration.0002`. |

The admin page and the API write only values that changed, so re-submitting a form does not claim the settings it did not change.

### Settings the deployment manages

Besides the last writer, a setting records in `managed_by` what re-applies it on every deploy. A change made anywhere else lasts only until the next deploy.

- `override_settings FILE --lock` is how the image's `init-whitelabeling` applies its files on every start. It records the file in `managed_by` and locks the settings: `POST /api/override-settings/` answers 400 naming the file, and the Django admin shows them read-only. Re-submitting the current value is not an error.
- `init_matrix_settings` records itself in `managed_by` but does not lock: `MATRIX_TOKENS_MANAGED_BY` hands the Matrix settings between the deployment and the Setup wizard.
- A file applied without `--lock`, such as a one-off fix or input piped through `/dev/stdin`, writes its values and manages nothing.
- A file applied with `--if-unset` (`languages.yaml`) only seeds settings without a value; they are the administrators' to change.

A setting is handed back to administrators, keeping its value, when the file or command that manages it runs without it, or when its file is applied with `--if-unset`.

A file is recorded by its name, not its path, so any file of the same name acts for the deployed one: `override_settings /tmp/whitelabeling.yaml --if-unset` hands back everything the deployed `whitelabeling.yaml` manages, and the same file with `--lock` hands back what it does not set. Give one-off files a name of their own.

`waldur override_settings --unlock SETTING` only lifts the lock: while the file still holds the setting, the next deploy puts its value back and locks it again.

Settings Waldur changes itself while running (`REMOTE_EDUTEAMS_REFRESH_TOKEN`, `TELEMETRY_DEPLOYMENT_ID`) are only given a first value from a file, never re-applied or locked. A key in a file that is not a setting is reported and skipped.

`GET /api/override-settings/sources/` lists the stored values with `source`, `source_detail`, `locked` and `managed_by`, for staff and support. `waldur dump_settings --managed-only out.yaml` dumps the settings a deploy re-applies, each under a comment naming its file or command.

`override_constance_settings` and `dump_constance_settings` are the former names of `override_settings` and `dump_settings` and still work, for deployments that call them.

## Cached public configuration

`/api/configuration/` serves a cached copy of the public settings, the feature flags and the default identity provider. A change drops the copy immediately, and a short safety-net timeout (`waldur_core.core.public_settings_cache.CACHE_TIMEOUT`) bounds recovery if a drop is bypassed or interrupted. Writes through `config`, `Setting.objects.set()` or a settings group, deleting a `Setting`, and saving or deleting a `Feature` or an `IdentityProvider` drop it on their own. A bulk write that sends no signals (`bulk_create`, `QuerySet.update()`, raw SQL) has to call `waldur_core.core.public_settings_cache.drop()` itself.

Do not delete the cache key directly. Inside a transaction, a request can still read the old values before the commit and store them afterwards; `drop()` makes sure that such a copy is not served.

## Frontend Integration

Settings are automatically exported to the frontend via:
1.  **Metadata API**: `/api/metadata/settings/` provides the structured data.
2.  **Type Generation**: The `uv run waldur print_settings_description` command generates `SettingsDescription.ts` in HomePort, allowing for typed access and generic form rendering.

### Generic Rendering
The HomePort UI iterates through these settings and uses the `type` and `options` metadata to determine which component to render. The backend automatically merges `CONSTANCE_CONFIG` and `CONSTANCE_CONFIG_CHOICES` when exporting metadata.
