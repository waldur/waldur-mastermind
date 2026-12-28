# Settings Policy

Settings configure the behavior of Waldur deployments for both core functionality and plugins.

## Plugin Settings

Plugins define their settings in `extension.py`. Not all settings are intended for production override - plugin developers are responsible for documenting which settings can be safely modified.

## Deployment Settings

### Environment Variables

The recommended approach for Docker-based deployments is to use environment variables. Common variables include:

| Variable | Description |
|----------|-------------|
| `GLOBAL_SECRET_KEY` | Django secret key (required) |
| `GLOBAL_DEBUG` | Enable debug mode (default: false) |
| `POSTGRESQL_HOST` | Database host |
| `POSTGRESQL_NAME` | Database name |
| `POSTGRESQL_USER` | Database user |
| `POSTGRESQL_PASSWORD` | Database password |
| `SENTRY_DSN` | Sentry error tracking DSN |
| `AUTH_TOKEN_LIFETIME` | Token lifetime in seconds |
| `FIELD_ENCRYPTION_KEY` | Fernet key for encrypting secret DB columns (resource API keys, service settings credentials, offering secret options); falls back to a SECRET_KEY-derived key with a warning. See [Field encryption](field-encryption.md) |
| `FIELD_ENCRYPTION_KEY_FALLBACKS` | Comma-separated previous encryption keys, kept readable during key rotation |

See the [Configuration Guide](admin/configuration-guide.md) for a complete list.

### Configuration Files

Additional configuration files can be placed in `/etc/waldur/` (or the directory specified by `WALDUR_BASE_CONFIG_DIR`):

| File | Purpose |
|------|---------|
| `override.conf.py` | Override any Django/Waldur settings |
| `logging.conf.py` | Logging configuration (optional; the image ships none) |
| `saml2.conf.py` | SAML2 authentication configuration |

These files are loaded in order, allowing later files to override earlier settings.

They are `exec`'d after the base settings, so a file that *assigns* a setting
replaces it wholesale. For dict-valued settings such as `LOGGING`, mutate in
place — `LOGGING['loggers']['mylogger'] = {...}` — or the rest of the
configuration is silently discarded. Logger levels that should apply to every
deployment belong in `waldur_core/server/base_settings.py`, not here.

### Startup Warnings

Every `waldur` command that runs Django's system checks compares the `WALDUR_*`
dictionaries with their declarations in `waldur_core/core/metadata.py` and in the
plugins' `extension.py`. That includes the commands of `initdb`, so the warnings are
in the output of the init job. To see them at any time, run `waldur check`.

| ID | Meaning |
|----|---------|
| `waldur.settings.W001` | A key that is not declared, such as a misspelled one: nothing reads it |
| `waldur.settings.W002` | A key that is the name of a [runtime setting](constance-settings.md): its value in the file has no effect |
| `waldur.settings.W003` | A dictionary that lost declared keys, usually because the file assigned a whole new one |
| `waldur.settings.W004` | A value in a plugin's dictionary whose type differs from that of the default |

They never stop a deployment, and they name keys and types but not values. The
content of nested dictionaries, such as `WALDUR_INVOICES['ISSUER_DETAILS']`, is not
checked. A wrong type in a section of `metadata.py` is an error, `waldur.E001`.

### Frontend Features

Frontend feature flags are configured through the `WALDUR_CORE` settings. See the [Features documentation](admin/features.md) for available options.
