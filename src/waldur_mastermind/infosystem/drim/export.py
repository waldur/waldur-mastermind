"""The validation history as auditors take it away: CSV rows and an HTML
report of a period."""

import csv
import io
from typing import cast

from django.template.loader import render_to_string
from django.utils import timezone
from rest_framework import renderers

from .. import enums, models
from . import durations, protection

LEVEL_COLUMNS = [
    column
    for level in enums.DRValidationLevels.values
    for column in (f"{level}_verdict", f"{level}_seconds")
]
COLUMNS = [
    "uuid",
    "number",
    "organization",
    "environment",
    "environment_uuid",
    "revision",
    "verdict",
    "started_at",
    "finished_at",
    "executed",
    "clone_seconds",
    "torn_down",
    *LEVEL_COLUMNS,
    "report_path",
    "report_sha256",
    "signature_algorithm",
    "public_key_fingerprint",
]
# A cell a spreadsheet would read as a formula.
FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _cell(value):
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    text = str(value)
    if text.startswith(FORMULA_START):
        return "'" + text
    return text


def rows(runs) -> list[dict]:
    result = []
    for run in runs:
        row = {
            "uuid": run.uuid.hex,
            "number": run.number,
            "organization": run.environment.customer.name,
            "environment": run.environment.name,
            "environment_uuid": run.environment.uuid.hex,
            "revision": run.revision,
            "verdict": run.verdict,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "executed": run.executed,
            "clone_seconds": run.clone_seconds,
            "torn_down": run.torn_down,
            "report_path": run.report_path,
            "report_sha256": run.report_sha256,
            "signature_algorithm": run.signature_algorithm,
            "public_key_fingerprint": run.public_key_fingerprint,
        }
        for level in run.levels.all():
            row[f"{level.level}_verdict"] = level.verdict
            row[f"{level.level}_seconds"] = level.seconds
        result.append(row)
    return result


class CSVRenderer(renderers.BaseRenderer):
    """Rows of dicts as CSV; anything else, an error say, as one row."""

    media_type = "text/csv"
    format = "csv"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if data is None:
            return b""
        items = data if isinstance(data, list) else [data]
        items = [item if isinstance(item, dict) else {"value": item} for item in items]
        columns = COLUMNS if items and set(items[0]) <= set(COLUMNS) else None
        if columns is None:
            columns = []
            for item in items:
                columns += [key for key in item if key not in columns]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(columns)
        for item in items:
            writer.writerow([_cell(item.get(column)) for column in columns])
        return buffer.getvalue().encode(cast("str", self.charset))


def report_html(environment, runs, period_from, period_to) -> str:
    """The validation history of a period as a page that needs nothing
    else to be read or archived."""
    policy = models.DRPolicy.objects.filter(environment=environment).first()
    if policy is None:
        policy = models.DRPolicy(environment=environment)
    state = protection.protection(policy)
    runs = list(runs)
    counts = {
        verdict: sum(1 for run in runs if run.verdict == verdict)
        for verdict in enums.DRValidationVerdicts.values
    }
    return render_to_string(
        "infosystem/dr_validation_report.html",
        {
            "environment": environment,
            "organization": environment.customer,
            "rpo": durations.normalize(policy.rpo_seconds),
            "rto": durations.normalize(policy.rto_seconds),
            "validate_every": durations.normalize(policy.validate_every_seconds),
            "protection": state,
            "runs": runs,
            "levels": enums.DRValidationLevels.values,
            "counts": counts,
            "period_from": period_from,
            "period_to": period_to,
            "generated_at": timezone.now(),
        },
    )
