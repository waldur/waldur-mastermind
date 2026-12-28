# Dynamic Settings

Waldur keeps the settings administrators change at runtime in its own settings store, `waldur_core.configuration`: changes made in the UI, the API or the Django admin take effect without restarting the application. A setting that was never changed has no stored row and reads as its default. The store replaced django-constance and keeps its setting definitions, so the names below still carry the `CONSTANCE_` prefix.

Code reads a setting through its typed group (`PatSettings.load().enabled`). Semgrep refuses `config.<KEY>` outside tests. `getattr(config, key)` stays for code that looks a setting up by a computed name. Tests change one with `waldur_core.configuration.testing.override_config`.

## Typed groups

Settings are declared in a **settings group**: a frozen dataclass in `settings_groups.py` of the app that owns them. `constance_settings.py` holds the order of the sections and the field types; a test refuses a setting there.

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
- `secret=True` encrypts the stored value and hides it in API responses and in the group's `repr()`. `public=True` serves the setting to everyone in `/api/configuration/`. `choices` makes a string a selection from a list. See [Field types](#field-types).
- `min_value` and `max_value` limit a whole number. See [Rules](#rules).
- `fieldset` is the title of the settings section. Several groups may share one, and a setting that belongs in another section names it: `setting(..., fieldset="VAT")`. HomePort looks sections up by title, so do not change it.
- `prefix` is what most keys of the group have in common. A setting without it names its key: `currency_name: str = setting(key="CURRENCY_NAME", ...)`. The prefix is empty if the keys have nothing in common, or if a field would be unclear without it, and then a field is the key in lower case.
- Group settings by topic, not by section or reader: add a setting to the group that covers its topic. A test refuses a group of one or two settings next to other groups of the module, unless `SMALL_GROUPS` in `test_declarations.py` names it. Name one there if no other group covers its topic; do not put unrelated settings together to avoid it.
- A group belongs to the lowest layer that reads it, or `tach` rejects the import.
- `declared_in(settings_groups)` collects the groups of a module. An extension returns them from `WaldurExtension.settings_groups()`; for `waldur_core` apps `base_settings.py` names the modules.
- `settings_groups.py` is imported while Django settings load, so it must not import models.

`base_settings.py` builds `CONSTANCE_CONFIG`, its choices, fieldsets and public settings from the groups. Startup fails if a key is declared twice or two groups share a slug.

```python
pat = PatSettings.load()  # all fields, in one query
pat.max_lifetime_days

# Both fields, or neither if one of them is locked by the deployment
PatSettings.change(
    {"enabled": True, "max_lifetime_days": 30}, source=Source.API, user=request.user
)
```

`load()` returns a snapshot: call it where the values are needed and do not keep it. A list is a tuple and a dictionary a read-only mapping there, so do not test them with `isinstance(value, list)`. Tests still use `override_config(PAT_ENABLED=True)`.

### Field types

The annotation of a field, with `choices` or `kind`, decides its field type: how the setting is edited and which type `/api/metadata/settings/` reports.

| Annotation | Field type |
|---|---|
| `bool`, `int`, `str` | told from the default |
| `str` with `choices` | `choice_field` |
| `str` with `secret=True` | `secret_field` |
| `str` with `kind=SettingKind.URL`, `EMAIL`, `COLOR`, `HTML`, `MARKDOWN`, `TEXT`, `NON_EMPTY` or `ISSUE_KEY_PREFIX` | the one of that kind, such as `url_field` |
| `tuple[str, ...]`, `tuple[int, ...]` | `list_field` |
| `tuple[str, ...]` with `choices` | `multiple_choice_field` |
| `tuple[str, ...]` with `kind=SettingKind.COUNTRY_LIST` | `country_list_field` |
| `Mapping[str, Any]`, `Mapping[str, str]` | `dict_field` |
| `tuple[Mapping[str, Any], ...]` | `json_list_field` |
| `str` with `kind=SettingKind.IMAGE` | `image_field` |
| `Mapping[str, str]` with `kind=SettingKind.MULTILINGUAL_IMAGE` | `multilingual_image_field` |

```python
docs_url: str = setting(default="", kind=SettingKind.URL, help_text="...")
reminders: tuple[int, ...] = setting(default=(7, 1), help_text="...")
run_options: Mapping[str, Any] = setting(default={"mem_limit": "512m"}, help_text="...")
```

Import `Mapping` from `collections.abc`. Startup fails for any other annotation.

Choices come from a `TextChoices` in `enums.py` of the app, and a default is the `.value` of a member:

```python
sidebar_style: str = setting(
    default=SidebarStyles.DARK.value, choices=SidebarStyles.choices, help_text="..."
)
```

If a setting takes a value that is not a member, such as an empty or a former one, add it to the choices of that setting and not to the enum: `[("", "Not configured"), *Providers.choices]`.

- A snapshot has its own copy of a list or a dictionary, so changing it changes neither the stored value nor the default. The outer level is read-only; call `dict()` on it where a library needs a real dictionary. `config.<KEY>` still returns a plain `list` or `dict`.
- Numbers of a `tuple[int, ...]` that arrive as text, as from the Django admin, are stored as numbers.
- An item of a stored list or dictionary that does not have the declared type, or is no longer among the choices, is left out of the snapshot and logged once.
- If an empty list lifts a restriction, as in `SSH_KEY_ALLOWED_TYPES`, declare it with `empty_allows_all=True`. A stored list without a single usable item then reads as the default, not as empty.
- An image is held as the path it is stored under, and a multilingual image as a path for each language. An upload is saved first, and its path is what the rule checks. A language without an image is not stored.

### Rules

The declared type, choices, kind and limits are the rule of a setting. `Setting.objects.set()` applies it, so it holds for every writer: the settings API, the Django admin, `override_settings`, `PatSettings.change()` and `config.<KEY> = value`. A refused value raises `SettingRefused`, which an API endpoint returns as a 400 for that setting. `override_settings` reports the setting, skips it and applies the rest of the file.

- Only a new value is checked. A value stored before the limit was added keeps working, writing the same value again is accepted, and other settings can still be saved.
- `None`, which resets a setting to its default in Python writes (`Setting.objects.set()`, `PatSettings.change()`, `config.<KEY> = None`), is always accepted.
- An email address, a URL, an issue key prefix and a text that must not be empty are checked. A color is checked by the settings API only, because the Django admin has always taken any text for it.
- Startup fails if a default breaks its own rule.
- A check that none of these can express is a `validator`: a function that raises Django's `ValidationError`, such as `validate_notification_emails`. A secret setting cannot have one, because the message may quote the value.
- `override_config` in tests is not checked.

A new limit can make a deployment file lose a value it has always set, so name it in the commit message, from which the changelog is written.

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
