# Waldur Development Scripts

This directory contains utility scripts for Waldur development, testing, and data generation.

## Demo Preset Data Generation

### generate_preset_billing_data.py

Generates realistic billing and reporting demo data for Waldur preset files. This is useful for:

- Frontend chart validation
- Reporting feature testing
- Demo environment setup

**Generated data includes:**

- Invoices (configurable months of history)
- Invoice items (per-resource breakdown)
- Customer credits
- Project credits
- Component usages (with growth trends)
- Component user usages (per-user breakdown)

**Usage:**

```bash
# Generate 12 months of billing data (default)
python scripts/generate_preset_billing_data.py src/waldur_mastermind/demo_presets/presets/ai_factory.json

# Generate 6 months of data
python scripts/generate_preset_billing_data.py my_preset.json --months 6

# Save to a different file
python scripts/generate_preset_billing_data.py input.json --output output_with_billing.json

# Use a seed for reproducible output
python scripts/generate_preset_billing_data.py preset.json --seed 42
```

**Prerequisites:**

The input preset must have:

- `customers` - Organizations to generate invoices for
- `projects` - Projects to allocate costs to
- `resources` - Resources to generate usage for
- `offerings` - Service offerings
- `offering_components` - Components for usage tracking

## Changelog Generation

### generate_ansible_changelog.py

Generates changelog entries from git commits for Ansible deployment.

```bash
python scripts/generate_ansible_changelog.py
```

## Testing and Simulation

### access_log_emulator.py

Emulates access log patterns for load testing and log analysis development.

### simulate_rabbitmq_load.py

Simulates RabbitMQ message load for testing message queue performance and celery task processing.

### matrix_capacity/

Load test of the Matrix homeserver: holds N chat drawers open and measures message delivery. For a test
deployment only, as it creates synthetic users and rooms. See [matrix_capacity/README.md](matrix_capacity/README.md).

## Documentation Validation

### validate_docs.py

Validates documentation files for correctness and consistency.

```bash
python scripts/validate_docs.py
```

### check_unused_code.py

Finds functions, classes, methods and module constants in `src/` whose name appears nowhere else in the repository, or only in tests. CI runs it as `Check unused code` and fails on new ones.

```bash
uv run python scripts/check_unused_code.py           # every unused definition
uv run python scripts/check_unused_code.py --check   # what CI runs
uv run python scripts/check_unused_code.py --write   # drop removed code from the record
```

When the job fails on your code, either remove the definition, along with the tests that only cover it, or, if something outside the repository or a framework uses it or tests need it to be there, add it to `allowed` in `docs/architecture/unused-code.json` with the reason:

```json
"src/waldur_core/logging/log.py::TCPEventHandler": "Named in the logging configuration of a deployment, see docs/core-concepts/logging.md."
```

`baseline` and `tests_only` in the same file list the code that was unused, or used only by tests, when each check was added; they should only shrink.

The match is by name. For functions and classes whose name is defined more than once, the script also asks ty's language server which definition each use is of (`scripts/ty_references.py`), so an unused `retry` is found although another `retry` is used. A method that shares its name with a used one is not found. ty reads the modules of the checkout the script is in; an error that it "does not see this checkout's modules" means it did not.

Classes found through `__subclasses__()`, names built with `getattr` and the hooks Django calls are recognized; the module docstring lists the rules.

### check_docs_api.py

Checks the API calls the guides in `docs/` show against the OpenAPI schema: unknown paths, methods a path does not accept, and undeclared query parameters. Known problems are recorded in `docs/architecture/docs-api-baseline.json`; `--check` fails on a new one and on a recorded one that was fixed but not removed. `--write` records fixes only; `--write --accept-new` also records new problems, as a deliberate step. See *The Guides' API Calls* in `docs/guides/openapi.md`.

```bash
DJANGO_SETTINGS_MODULE=waldur_core.server.doc_settings uv run waldur spectacular --file /tmp/schema.yaml
uv run python scripts/check_docs_api.py /tmp/schema.yaml --check
```

## Migration checks

### check_migration_exclusive_locks.py

Checks migration files added since the merge base. It fails when one migration takes an exclusive lock on more than one table that already existed, which can deadlock an upgrade while the previous release is still serving. The check reads the files only; it does not open a database.

A migration that has to keep those locks in one transaction can say why:

```python
# migration-lock-allow: <why these tables have to be locked together>
```

```bash
uv run python scripts/check_migration_exclusive_locks.py
```

With no arguments it diffs against the merge base of `origin/develop`. In CI it uses the merge request base.

Exit 2 means a new migration broke the rule, and the CI job reports that without failing the pipeline. Exit 1 means the check itself could not run, and that does fail the pipeline.

## Adding New Scripts

When adding new scripts to this directory:

1. Include a docstring explaining the script's purpose
2. Use `argparse` for command-line arguments
3. Add usage examples to this README
4. Make the script executable: `chmod +x script_name.py`
5. Follow Python best practices (type hints, error handling)
