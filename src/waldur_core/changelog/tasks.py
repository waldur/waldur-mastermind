import logging

from celery import shared_task
from django.apps import apps
from django.conf import settings
from django.utils import timezone

from waldur_core import __version__
from waldur_core.changelog.models import ChangelogImpactAnalysis
from waldur_core.changelog.utils import (
    compare_versions,
    fetch_changelog_index,
    fetch_changelog_release,
    get_active_plugins,
    get_customized_settings,
    get_latest_version,
    get_pending_versions,
    select_new_entries,
)
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.core.settings_groups import SiteSettings, UpdateCheckSettings
from waldur_core.media.validators import parse_email_list

logger = logging.getLogger(__name__)

# compute_changelog_impact() builds ORM filter() calls from "model"/"filter"
# and "filter" values in changelog entries fetched from docs.waldur.com. That
# JSON is remote, unauthenticated input: without a restriction here, a
# compromised or MITM'd response could pick any installed model and any
# filter kwargs, turning count() into a blind oracle over arbitrary data
# (e.g. narrowing User.password__startswith one guess at a time). Only these
# (model, field) combinations may be filtered on, and only with exact-match
# lookups - no "__" chains, which would otherwise allow relation traversal
# or lookups like __icontains/__startswith that widen the oracle further.
# Extending this list is a deliberate, reviewed code change, not something
# a changelog entry can request on its own.
ALLOWED_IMPACT_MODELS = {
    "marketplace.Resource": {"state"},
    "marketplace.Offering": {"state", "type"},
    "marketplace.Order": {"state", "type"},
}
ALLOWED_USER_IMPACT_FIELDS = {"is_staff", "is_support", "is_active"}


def _is_allowed_filter(filter_kwargs, allowed_fields):
    return bool(filter_kwargs) and all(
        "__" not in key and key in allowed_fields for key in filter_kwargs
    )


def _analyze_entry(entry, entry_id, active_plugins, customized_settings):
    """Build the impact-analysis result for a single changelog entry."""
    entry_result = {}

    # Count affected resources
    affected_resources = entry.get("impact", {}).get("affected_resources", {})
    model_path = affected_resources.get("model")
    model_filter = affected_resources.get("filter")
    if model_path and model_filter:
        allowed_fields = ALLOWED_IMPACT_MODELS.get(model_path)
        if allowed_fields is None or not _is_allowed_filter(
            model_filter, allowed_fields
        ):
            logger.warning(
                "Skipping affected-resources count for %s: "
                "model '%s' or filter fields %s are not allowlisted",
                entry_id,
                model_path,
                list(model_filter),
            )
        else:
            try:
                Model = apps.get_model(model_path)
                count = Model.objects.filter(**model_filter).count()
                entry_result["affected_resources_count"] = count
            except Exception as e:
                logger.warning(
                    "Failed to count affected resources for %s: %s", entry_id, e
                )

    # Count affected users
    affected_users = entry.get("impact", {}).get("affected_users", {})
    user_filter = affected_users.get("filter")
    if user_filter:
        if not _is_allowed_filter(user_filter, ALLOWED_USER_IMPACT_FIELDS):
            logger.warning(
                "Skipping affected-users count for %s: filter fields %s are not allowlisted",
                entry_id,
                list(user_filter),
            )
        else:
            try:
                count = User.objects.filter(**user_filter).count()
                entry_result["affected_users_count"] = count
            except Exception as e:
                logger.warning("Failed to count affected users for %s: %s", entry_id, e)

    # Settings diffs. relevant_when.settings names come from remote,
    # unauthenticated JSON with no allowlist, and this result is served to
    # staff *and support* via /api/changelog/pending/ - never store or
    # return the actual constance value (current_value/default_value), only
    # whether it's customized. That's all relevance matching ever needs;
    # storing the real value would leak secret_field settings (API keys,
    # passwords, ...) in plaintext to anyone who can read the endpoint.
    relevant_settings = entry.get("relevant_when", {}).get("settings", [])
    if relevant_settings:
        entry_result["settings_analysis"] = {
            setting_key: {"is_customized": setting_key in customized_settings}
            for setting_key in relevant_settings
        }

    # Plugin state
    relevant_plugins = entry.get("relevant_when", {}).get("plugins", [])
    if relevant_plugins:
        plugin_analysis = {}
        for plugin in relevant_plugins:
            plugin_analysis[plugin] = {
                "installed": plugin in active_plugins,
            }
        entry_result["plugin_analysis"] = plugin_analysis

    return entry_result


@shared_task(name="waldur_core.changelog.compute_changelog_impact")
def compute_changelog_impact(current_version, target_version):
    """Compute deployment-specific impact analysis for pending changelog entries.

    Runs as a background task to avoid blocking API responses.
    Results are stored in ChangelogImpactAnalysis model.
    """
    if not settings.WALDUR_CORE.get("CHANGELOG_ENABLED", True):
        return

    analysis, _ = ChangelogImpactAnalysis.objects.get_or_create(
        current_version=current_version,
        target_version=target_version,
        defaults={"status": ChangelogImpactAnalysis.Status.PENDING},
    )
    analysis.status = ChangelogImpactAnalysis.Status.RUNNING
    analysis.save(update_fields=["status"])

    try:
        results = {}
        pending = get_pending_versions(current_version)
        pending = [
            release_info
            for release_info in pending
            if compare_versions(release_info["version"], target_version) <= 0
        ]
        active_plugins = get_active_plugins()
        customized_settings = get_customized_settings()

        releases = []
        for release_info in pending:
            release_data = fetch_changelog_release(release_info["version"])
            if release_data:
                releases.append((release_info, release_data))

        for _release_info, _release_data, entries in select_new_entries(
            current_version, releases
        ):
            for entry in entries:
                entry_id = entry.get("id")
                if not entry_id:
                    continue

                # One malformed entry (e.g. a null "impact" from bad remote
                # data) must not sink the whole analysis and the valid
                # entries alongside it - skip and log just this one.
                try:
                    entry_result = _analyze_entry(
                        entry, entry_id, active_plugins, customized_settings
                    )
                except Exception as e:
                    logger.warning(
                        "Skipping malformed changelog entry %s: %s", entry_id, e
                    )
                    continue

                if entry_result:
                    results[entry_id] = entry_result

        analysis.results = results
        analysis.status = ChangelogImpactAnalysis.Status.COMPLETED
        analysis.computed_at = timezone.now()
        analysis.save(update_fields=["results", "status", "computed_at"])
        logger.info(
            "Changelog impact analysis completed: %s -> %s (%d entries analyzed)",
            current_version,
            target_version,
            len(results),
        )

    except Exception as e:
        logger.error(
            "Changelog impact analysis failed for %s -> %s: %s",
            current_version,
            target_version,
            e,
        )
        analysis.status = ChangelogImpactAnalysis.Status.FAILED
        analysis.error_message = str(e)
        analysis.save(update_fields=["status", "error_message"])


VERSION_UPDATE_NOTIFICATION_KEY = "core.version_update_available"
# The same upgrade guides the "Upgrade available" dialog in the UI links to.
HELM_UPGRADE_URL = "https://docs.waldur.com/latest/admin-guide/deployment/helm/"
DOCKER_COMPOSE_UPGRADE_URL = (
    "https://docs.waldur.com/latest/admin-guide/deployment/docker-compose/"
)


@shared_task(name="waldur_core.send_version_update_notification")
def send_version_update_notification():
    """Email VERSION_UPDATE_NOTIFICATION_EMAILS when a newer Waldur release exists.

    The version is chosen the way the "Upgrade available" dialog chooses it
    from the changelog index, but without the dialog's fallback to the latest
    GitHub tag when the index cannot be fetched: that tag may be a release
    candidate, which a stable deployment must not be told to upgrade to, and
    unlike the dialog an email cannot be taken back on the next check.

    Each address receives each release once: VersionUpdateNotification records
    who was told about which version, so an address added later still gets the
    current release and the daily run stays quiet otherwise.
    """
    # The address list is the on/off switch, as for Customer.notification_emails:
    # empty means nobody asked for these emails.
    # Keyed by the lowercased address, the form recorded per release.
    recipients = {
        address.lower(): address
        for address in parse_email_list(
            UpdateCheckSettings.load().version_update_notification_emails
        )
    }
    if not recipients:
        return

    index_data = fetch_changelog_index()
    if not index_data:
        return

    latest_version = get_latest_version(index_data, __version__)
    if not latest_version or compare_versions(latest_version, __version__) <= 0:
        return

    notified = set(
        core_models.VersionUpdateNotification.objects.filter(
            version=latest_version, recipient__in=list(recipients)
        ).values_list("recipient", flat=True)
    )
    pending = {
        key: address for key, address in recipients.items() if key not in notified
    }
    if not pending:
        return

    # broadcast_mail drops a disabled notification without saying so to the
    # caller. Check first, so nobody is recorded as notified and the mail
    # still goes out once an operator enables the notification. Whether it is
    # enabled is the deployment's choice: load_notifications creates the row
    # from notifications.json on every deploy. A warning, because the operator
    # switched these emails on and would otherwise get no hint why none arrive.
    if not core_models.Notification.objects.filter(
        key=VERSION_UPDATE_NOTIFICATION_KEY, enabled=True
    ).exists():
        logger.warning(
            "VERSION_UPDATE_NOTIFICATION_EMAILS is set, but notification '%s' is "
            "missing or disabled, so no update notification for Waldur %s was "
            "sent. Enable it under Administration -> Notifications or in "
            "notifications.json.",
            VERSION_UPDATE_NOTIFICATION_KEY,
            latest_version,
        )
        return

    context = {
        "site_name": SiteSettings.load().site_name,
        "current_version": __version__,
        "latest_version": latest_version,
        "helm_upgrade_url": HELM_UPGRADE_URL,
        "docker_compose_upgrade_url": DOCKER_COMPOSE_UPGRADE_URL,
    }
    # Record only the addresses the mail actually went to: broadcast_mail
    # logs a failed recipient and carries on, and that address must be
    # retried on the next run rather than marked as told.
    sent = core_utils.broadcast_mail(
        "core", "version_update_available", context, list(pending.values())
    )
    core_models.VersionUpdateNotification.objects.bulk_create(
        [
            core_models.VersionUpdateNotification(
                version=latest_version, recipient=address.lower()
            )
            for address in sent
        ],
        ignore_conflicts=True,
    )
    logger.info(
        "Sent update notification for Waldur %s to %d of %d recipient(s).",
        latest_version,
        len(sent),
        len(pending),
    )
