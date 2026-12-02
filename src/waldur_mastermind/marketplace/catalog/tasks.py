import logging
from datetime import timedelta

from celery import shared_task
from django.contrib.contenttypes.models import ContentType
from django.db.models import Count, F, Q
from django.utils import timezone

from waldur_core.configuration import config
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.models import RoleAvailability, UserRole
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)


@shared_task(name="waldur_mastermind.marketplace.tasks.create_screenshot_thumbnail")
def create_screenshot_thumbnail(uuid):
    """Create a thumbnail for a screenshot."""
    screenshot = catalog_models.Screenshot.objects.get(uuid=uuid)
    catalog_utils.create_screenshot_thumbnail(screenshot)


def copy_future_price_to_current_price():
    for component in catalog_models.PlanComponent.objects.exclude(
        future_price=F("price")
    ).exclude(future_price__isnull=True):
        component.price = component.future_price
        component.save(update_fields=["price"])


@shared_task(name="waldur_mastermind.marketplace.update_daily_consent_history")
def update_daily_consent_history():
    """
    Daily task to update consent history statistics for dashboard reporting.
    Uses quota system + DailyQuotaHistory for historical tracking.
    """
    today = timezone.now().date()
    yesterday = today - timedelta(days=1)

    offerings_with_tos = (
        catalog_models.Offering.objects.filter(terms_of_service_configs__is_active=True)
        .distinct()
        .annotate(
            active_users_count=Count(
                "offeringuser",
                filter=Q(offeringuser__state=marketplace_enums.OfferingUserStates.OK),
                distinct=True,
            ),
            total_users_count=Count("offeringuser", distinct=True),
            accepted_consents_count=Count(
                "user_consents",
                filter=Q(user_consents__revocation_date__isnull=True),
                distinct=True,
            ),
            revoked_consents_count=Count(
                "user_consents",
                filter=Q(user_consents__revocation_date__isnull=False),
                distinct=True,
            ),
            revoked_consents_today=Count(
                "user_consents",
                filter=Q(user_consents__revocation_date__date=yesterday),
                distinct=True,
            ),
        )
    )

    quota_records = []

    for offering in offerings_with_tos:
        total_consents_count = (
            offering.accepted_consents_count + offering.revoked_consents_count
        )

        offering.set_quota_usage("active_users_count", offering.active_users_count)
        offering.set_quota_usage("total_users_count", offering.total_users_count)
        offering.set_quota_usage(
            "accepted_consents_count", offering.accepted_consents_count
        )
        offering.set_quota_usage(
            "revoked_consents_count", offering.revoked_consents_count
        )
        offering.set_quota_usage("total_consents_count", total_consents_count)
        offering.set_quota_usage(
            "revoked_consents_today", offering.revoked_consents_today
        )

        quota_records.extend(
            [
                (offering, "active_users_count", offering.active_users_count, today),
                (offering, "total_users_count", offering.total_users_count, today),
                (
                    offering,
                    "accepted_consents_count",
                    offering.accepted_consents_count,
                    today,
                ),
                (
                    offering,
                    "revoked_consents_count",
                    offering.revoked_consents_count,
                    today,
                ),
                (offering, "total_consents_count", total_consents_count, today),
                (
                    offering,
                    "revoked_consents_today",
                    offering.revoked_consents_today,
                    today,
                ),
            ]
        )

    # Bulk create all quota history records
    hooks.record_daily_quotas(quota_records)

    updated_count = offerings_with_tos.count()

    if updated_count == 0:
        logger.info("No offerings with ToS found")
    else:
        logger.info(f"Updated consent history for {updated_count} offerings")


@shared_task(name="waldur_mastermind.marketplace.send_tos_consent_notification")
def send_tos_consent_notification(offering_uuid, user_uuid):
    """Send notification to user about required ToS consent."""
    try:
        offering = catalog_models.Offering.objects.get(uuid=offering_uuid)
        user = core_models.User.objects.get(uuid=user_uuid)
    except (catalog_models.Offering.DoesNotExist, core_models.User.DoesNotExist):
        logger.warning(
            "Cannot send ToS consent notification. Offering %s or User %s not found.",
            offering_uuid,
            user_uuid,
        )
        return

    if not offering.has_terms_of_service():
        return

    if offering.check_user_consent(user):
        return

    active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
    if not active_tos:
        return

    tos_management_url = core_utils.format_homeport_link("profile/tos-management/")

    tos_link = active_tos.terms_of_service_link
    if not tos_link:
        tos_link = core_utils.format_homeport_link(
            "marketplace-public-offering/{offering_uuid}/",
            offering_uuid=offering.uuid.hex,
        )

    context = {
        "user": user,
        "offering": offering,
        "terms_of_service_link": tos_link,
        "tos_management_url": tos_management_url,
        "version": active_tos.version,
        "site_name": config.SITE_NAME,
    }

    logger.info(
        "Sending ToS consent notification to %s for offering %s",
        user.email,
        offering.name,
    )

    core_utils.broadcast_mail(
        "marketplace", "tos_consent_required", context, [user.email]
    )


@shared_task(name="waldur_mastermind.marketplace.send_tos_reconsent_notification")
def send_tos_reconsent_notification(offering_uuid, old_version, new_version):
    """Notify users about ToS update requiring re-consent."""
    try:
        offering = catalog_models.Offering.objects.get(uuid=offering_uuid)
    except catalog_models.Offering.DoesNotExist:
        logger.warning(
            "Cannot notify about ToS update. Offering %s not found.", offering_uuid
        )
        return

    active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
    if not active_tos or not active_tos.requires_reconsent:
        return

    offering_users = accounts_models.OfferingUser.objects.filter(
        offering=offering
    ).select_related("user")

    tos_management_url = core_utils.format_homeport_link("profile/tos-management/")

    tos_link = active_tos.terms_of_service_link
    if not tos_link:
        tos_link = core_utils.format_homeport_link(
            "marketplace-public-offering/{offering_uuid}/",
            offering_uuid=offering.uuid.hex,
        )

    for offering_user in offering_users:
        user = offering_user.user

        if user.is_staff or user.is_support:
            continue

        consent = catalog_models.UserOfferingConsent.objects.filter(
            user=user, offering=offering, revocation_date__isnull=True
        ).first()

        if consent and consent.version == active_tos.version:
            continue

        context = {
            "user": user,
            "offering": offering,
            "terms_of_service_link": tos_link,
            "tos_management_url": tos_management_url,
            "old_version": old_version,
            "new_version": new_version,
            "site_name": config.SITE_NAME,
        }

        logger.info(
            "Sending ToS re-consent notification to %s for offering %s (v%s -> v%s)",
            user.email,
            offering.name,
            old_version,
            new_version,
        )

        core_utils.broadcast_mail(
            "marketplace", "tos_reconsent_required", context, [user.email]
        )


@shared_task(name="waldur_mastermind.marketplace.revoke_outdated_consents")
def revoke_outdated_consents():
    """
    Revoke consents for users who haven't re-consented within grace period.

    Finds all active ToS with requires_reconsent=True where grace period has expired,
    and revokes all consents that don't match the current active ToS version.
    """
    now = timezone.now()
    tos_with_expired_grace_period = [
        tos
        for tos in catalog_models.OfferingTermsOfService.objects.filter(
            is_active=True,
            requires_reconsent=True,
        ).select_related("offering")
        if tos.grace_period_end and tos.grace_period_end <= now
    ]
    if not tos_with_expired_grace_period:
        logger.info("No expired ToS found")
        return

    tos_with_expired_grace_period_by_offering = {
        tos.offering.id: tos for tos in tos_with_expired_grace_period
    }
    outdated_consents = list(
        catalog_models.UserOfferingConsent.objects.filter(
            offering__id__in=tos_with_expired_grace_period_by_offering.keys(),
            revocation_date__isnull=True,
        ).select_related("user", "offering", "offering__customer")
    )
    if not outdated_consents:
        logger.info("No outdated consents found to revoke")
        return

    consents_to_revoke = []
    for consent in outdated_consents:
        tos = tos_with_expired_grace_period_by_offering[consent.offering.id]
        if consent.version != tos.version:
            consents_to_revoke.append((consent, tos))

    if not consents_to_revoke:
        logger.info("All consents are up to date nothing to revoke")
        return

    # Add consents by offering for better logging
    consents_by_offering = {}
    for consent, tos in consents_to_revoke:
        if tos.offering.id not in consents_by_offering:
            consents_by_offering[tos.offering.id] = {
                "tos": tos,
                "consents": [],
            }
        consents_by_offering[tos.offering.id]["consents"].append(consent)

    consents_ids = [consent.id for consent, _ in consents_to_revoke]
    catalog_models.UserOfferingConsent.objects.filter(id__in=consents_ids).update(
        revocation_date=now
    )

    revoked_count = len(consents_to_revoke)

    for offering_id, data in consents_by_offering.items():
        tos = data["tos"]
        count = len(data["consents"])
        logger.info(
            "Revoked %d outdated consents for offering %s "
            "(ToS version %s, grace period expired on %s)",
            count,
            tos.offering.name,
            tos.version,
            tos.grace_period_end.isoformat(),
        )

    for consent, tos in consents_to_revoke:
        event_logger.emit(
            "User {user_name} consent for offering {offering_name} has been revoked "
            "due to expired grace period. Grace period ended on {grace_end}.",
            event_type=EventType.TERMS_OF_SERVICE_CONSENT_REVOKED,
            event_context={
                "user": consent.user,
                "offering": consent.offering,
                "consent": consent,
                "version": consent.version,
                "old_version": consent.version,
                "new_version": tos.version,
                "grace_period_end": tos.grace_period_end.isoformat(),
                "user_name": consent.user.full_name or consent.user.username,
                "offering_name": consent.offering.name,
                "revocation_date": now,
                "grace_end": tos.grace_period_end.isoformat(),
            },
            scopes=[consent.offering, consent.offering.customer],
        )

    logger.info(
        f"Total of {revoked_count} outdated consents revoked across all offerings"
    )


def _revoke_user_roles_for_role_on_offering(role_id, offering):
    """Revoke active UserRoles for the given role whose scope is a
    Resource or ResourceProject under this offering. Used by the profile
    reconcile tasks when a role leaves the catalog."""
    resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
    rp_ct = ContentType.objects.get_for_model(resource_projects_models.ResourceProject)

    resource_ids = list(
        resources_models.Resource.objects.filter(offering=offering).values_list(
            "id", flat=True
        )
    )
    if not resource_ids:
        return

    rp_ids = list(
        resource_projects_models.ResourceProject.objects.filter(
            resource_id__in=resource_ids
        ).values_list("id", flat=True)
    )

    qs = UserRole.objects.filter(role_id=role_id, is_active=True).filter(
        Q(content_type=resource_ct, object_id__in=resource_ids)
        | Q(content_type=rp_ct, object_id__in=rp_ids)
    )
    for ur in qs:
        ur.revoke(reason="Role removed from offering profile")


@shared_task(
    name="waldur_mastermind.marketplace.reconcile_offering_profile_availabilities",
)
def reconcile_offering_profile_availabilities(profile_id):
    """Bring RoleAvailability rows in line with profile.roles for every
    offering bound to this profile.

    For each (offering, role-in-profile) pair, ensure a RoleAvailability
    row exists. For (offering, removed-role) pairs, delete the
    availability AND explicitly revoke active UserRoles on that offering's
    Resources / ResourceProjects — bypassing the "last availability =
    globally available" cascade rule that would otherwise leave them
    intact.
    """
    try:
        profile = catalog_models.OfferingProfile.objects.get(id=profile_id)
    except catalog_models.OfferingProfile.DoesNotExist:
        logger.info(
            "OfferingProfile id=%s no longer exists; skip reconcile.", profile_id
        )
        return

    offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
    target_role_ids = set(profile.roles.values_list("id", flat=True))
    offerings = list(profile.offerings.all())

    for offering in offerings:
        existing = RoleAvailability.objects.filter(
            content_type=offering_ct, object_id=offering.id
        )
        existing_role_ids = set(existing.values_list("role_id", flat=True))

        for role_id in target_role_ids - existing_role_ids:
            RoleAvailability.objects.get_or_create(
                role_id=role_id,
                content_type=offering_ct,
                object_id=offering.id,
            )

        # Drop availability rows for roles no longer in the profile catalog.
        # Per design, profile-bound offerings own their role catalog
        # exclusively (no mixing with custom roles), so any availability
        # outside target_role_ids is stale.
        stale_role_ids = list(
            existing.exclude(role_id__in=target_role_ids).values_list(
                "role_id", flat=True
            )
        )
        for role_id in stale_role_ids:
            _revoke_user_roles_for_role_on_offering(role_id, offering)
        if stale_role_ids:
            existing.filter(role_id__in=stale_role_ids).delete()


@shared_task(
    name="waldur_mastermind.marketplace.reconcile_offering_availabilities",
)
def reconcile_offering_availabilities(offering_id):
    """Reconcile RoleAvailability rows for a single offering against its
    current profile (if any). Used when offering.profile changes.

    When an offering leaves a profile, all profile-derived availability
    rows on that offering are deleted and matching UserRoles are revoked.
    """
    try:
        offering = catalog_models.Offering.objects.get(id=offering_id)
    except catalog_models.Offering.DoesNotExist:
        return

    offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
    existing = RoleAvailability.objects.filter(
        content_type=offering_ct, object_id=offering.id
    )

    if offering.profile is None:
        # Offering left the profile — drop ALL availability rows for it.
        # Per design, profile-bound offerings own their catalog
        # exclusively, so on unbinding the offering returns to "no
        # roles" until staff/owner re-creates them.
        stale_role_ids = list(existing.values_list("role_id", flat=True))
        for role_id in stale_role_ids:
            _revoke_user_roles_for_role_on_offering(role_id, offering)
        existing.delete()
        return

    profile_role_ids = set(offering.profile.roles.values_list("id", flat=True))
    existing_role_ids = set(existing.values_list("role_id", flat=True))

    for role_id in profile_role_ids - existing_role_ids:
        RoleAvailability.objects.get_or_create(
            role_id=role_id,
            content_type=offering_ct,
            object_id=offering.id,
        )

    # Drop rows not in the profile catalog (no mixing).
    stale_role_ids = list(
        existing.exclude(role_id__in=profile_role_ids).values_list("role_id", flat=True)
    )
    for role_id in stale_role_ids:
        _revoke_user_roles_for_role_on_offering(role_id, offering)
    if stale_role_ids:
        existing.filter(role_id__in=stale_role_ids).delete()
