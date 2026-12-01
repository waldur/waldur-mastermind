from datetime import timedelta

from django.utils import timezone

from waldur_core.changelog.models import ChangelogImpactAnalysis
from waldur_core.changelog.tasks import compute_changelog_impact
from waldur_core.changelog.utils import (
    build_changelog_summary,
    fetch_changelog_index,
    get_impact_analysis_target,
    get_latest_version,
    get_pending_versions,
)

# How long a PENDING/RUNNING analysis is trusted to still be in flight before
# it's treated as stuck (worker killed mid-task, status never updated) and
# re-queued. Also the cooldown before a FAILED analysis is retried - without
# one, remote data that reliably makes the task fail (e.g. finding 1d before
# it was fixed) gets it re-queued on every single /api/version/ call.
IMPACT_ANALYSIS_RETRY_COOLDOWN = timedelta(hours=1)
IMPACT_ANALYSIS_STALE_AGE = timedelta(hours=24)


def _trigger_impact_analysis_if_needed(current_version, target):
    """Schedule compute_changelog_impact when the analysis is missing, stale,
    failed (past a cooldown), or stuck in PENDING/RUNNING past the timeout."""
    analysis, created = ChangelogImpactAnalysis.objects.get_or_create(
        current_version=current_version,
        target_version=target,
        defaults={"status": ChangelogImpactAnalysis.Status.PENDING},
    )
    if created:
        compute_changelog_impact.delay(current_version, target)
        return

    now = timezone.now()
    Status = ChangelogImpactAnalysis.Status

    if analysis.status in (Status.PENDING, Status.RUNNING):
        if now - analysis.modified < IMPACT_ANALYSIS_RETRY_COOLDOWN:
            return  # still plausibly in flight
    elif analysis.status == Status.FAILED:
        if now - analysis.modified < IMPACT_ANALYSIS_RETRY_COOLDOWN:
            return  # retry later, don't hammer a reliably-failing task
    elif analysis.status == Status.COMPLETED:
        is_stale = (
            analysis.computed_at
            and now - analysis.computed_at > IMPACT_ANALYSIS_STALE_AGE
        )
        if not is_stale:
            return

    analysis.status = ChangelogImpactAnalysis.Status.PENDING
    analysis.save(update_fields=["status"])
    compute_changelog_impact.delay(current_version, target)


def populate_changelog_fields(response_data, current_version, fallback_latest_tag):
    """Add latest_version/changelog_summary to response_data, falling back to a
    legacy GitHub tag check when the changelog index is unavailable."""
    index_data = fetch_changelog_index()
    if not index_data:
        latest_version = fallback_latest_tag()
        if latest_version:
            response_data["latest_version"] = latest_version
        return

    latest_version = get_latest_version(index_data, current_version)
    if latest_version:
        response_data["latest_version"] = latest_version

    summary = build_changelog_summary(index_data, current_version)
    if not summary:
        return
    response_data["changelog_summary"] = summary

    pending = get_pending_versions(current_version, index_data)
    target = get_impact_analysis_target(pending)
    if target:
        _trigger_impact_analysis_if_needed(current_version, target)
