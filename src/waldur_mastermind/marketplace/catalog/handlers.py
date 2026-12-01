from decimal import Decimal

from django.db import transaction

from waldur_core.configuration import config
from waldur_core.core import encryption
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions import models as permission_models
from waldur_core.structure import models as structure_models
from waldur_mastermind.common.utils import price_has_changed
from waldur_mastermind.marketplace import (
    models,
)
from waldur_mastermind.marketplace.catalog import tasks as catalog_tasks
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.models import (
    Offering,
    OfferingComponent,
    Plan,
    PlanComponent,
    Resource,
    Screenshot,
)
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.secret_options import is_sensitive_key


def create_screenshot_thumbnail(sender, instance: Screenshot, created=False, **kwargs):
    """Create a thumbnail for a screenshot."""
    if not created:
        return

    transaction.on_commit(
        lambda: catalog_tasks.create_screenshot_thumbnail.delay(instance.uuid)
    )


def get_plan_component_scopes(plan_component: models.PlanComponent):
    offering = plan_component.plan.offering
    return [offering, offering.customer]


def get_offering_component_scopes(offering_component: models.OfferingComponent):
    offering = offering_component.offering
    return [offering, offering.customer]


def get_plan_scopes(plan: models.Plan):
    offering = plan.offering
    return [offering, offering.customer]


def revoke_roles_on_offering_deletion(sender, instance: Offering, **kwargs):
    """Revoke active user roles bound to an offering before it is deleted.

    Offering-scoped roles (e.g. Offering Manager) reference the offering through
    a GenericForeignKey, which has no database-level cascade. Without this
    handler, deleting an offering leaves behind active ``UserRole`` rows whose
    scope can no longer be resolved: they appear with an empty scope in the UI
    and cannot be revoked via the scope-based ``delete_user`` endpoint.

    Running on ``pre_delete`` means the offering still exists, so the scope
    resolves and the revocation is logged normally.
    """
    for permission in permission_models.UserRole.objects.filter(
        scope=instance, is_active=True
    ):
        permission.revoke(reason="Offering deletion")


def encrypt_secret_options_on_raw_save(sender, instance, raw=False, **kwargs):
    """Encrypt secret_options on a raw save (django-reversion revert, loaddata).

    A raw save skips the field's pre_save, so secret_options would be stored without
    encryption. On a revert it also arrives empty — the field is excluded from reversion
    — which would wipe the live credentials; restore the current value first in that
    case. Then encrypt here. skip_encrypted keeps an already-encrypted value (e.g. one
    that no configured key can decrypt) from being wrapped a second time.
    """
    if not raw:
        return

    data = instance.secret_options
    if not data and instance.pk:
        data = (
            sender._base_manager.filter(pk=instance.pk)
            .values_list("secret_options", flat=True)
            .first()
        ) or {}
    instance.secret_options = encryption.encrypt_dict_values(
        data, is_sensitive_key, skip_encrypted=True
    )


def update_category_offerings_count(sender, **kwargs):
    """Update the count of offerings for each category."""
    for category in models.Category.objects.all():
        value = models.Offering.objects.filter(
            category=category, state=OfferingStates.ACTIVE
        ).count()
        category.set_quota_usage("offering_count", value)


def delete_service_setting_when_offering_is_deleted(
    sender, instance: Offering, **kwargs
):
    """Delete service settings when an offering is deleted."""
    offering: models.Offering = instance
    try:
        service_settings = offering.scope
    except AttributeError:
        return

    if not isinstance(service_settings, structure_models.ServiceSettings):
        return

    service_settings.delete()


def update_customer_of_offering_if_project_has_been_moved(
    sender, project, old_customer, new_customer, **kwargs
):
    """Update the customer of an offering if the project has been moved."""
    for offering in models.Offering.objects.filter(
        project=project, customer=old_customer
    ):
        offering.customer = new_customer
        offering.save()

        #  Make sure that scope has an actual field customer, not property
        if (
            offering.scope
            and hasattr(offering.scope.__class__, "customer")
            and hasattr(offering.scope.__class__.customer, "field")
        ):
            offering.scope.customer = new_customer
            offering.scope.save()


def disable_empty_service_settings(offering):
    service_settings = getattr(offering, "scope", None)
    if not service_settings:
        return

    if not isinstance(service_settings, structure_models.ServiceSettings):
        return

    if (
        not models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .exists()
    ):
        service_settings.is_active = False
        service_settings.save(update_fields=["is_active"])


def enable_nonempty_service_settings(offering):
    service_settings = getattr(offering, "scope", None)
    if not service_settings:
        return

    if not isinstance(service_settings, structure_models.ServiceSettings):
        return

    if (
        models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .exists()
    ):
        service_settings.is_active = True
        service_settings.save(update_fields=["is_active"])


def disable_archived_service_settings_without_existing_resource(
    sender, instance: Resource, created=False, **kwargs
):
    """Disable archived service settings if there are no existing resources."""
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state != ResourceStates.TERMINATED:
        return

    offering: models.Offering = instance.offering

    if offering.state != OfferingStates.ARCHIVED:
        return

    disable_empty_service_settings(offering)


def disable_service_settings_without_existing_resource_when_archived(
    sender, instance: Offering, created=False, **kwargs
):
    """Disable service settings without existing resources when an offering is archived."""
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state != OfferingStates.ARCHIVED:
        return

    disable_empty_service_settings(instance)


def enable_service_settings_with_existing_resource(
    sender, instance: Resource, created=False, **kwargs
):
    """Enable service settings if there are existing resources."""
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state in [
        ResourceStates.TERMINATED,
        ResourceStates.TERMINATING,
    ]:
        return

    enable_nonempty_service_settings(instance.offering)


def enable_service_settings_when_not_archived(
    sender, instance: Offering, created=False, **kwargs
):
    """Enable service settings when an offering is not archived."""
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state == OfferingStates.ARCHIVED:
        return

    enable_nonempty_service_settings(instance)


def plan_component_has_been_updated(
    sender, instance: PlanComponent, created=False, **kwargs
):
    """Log plan component updates."""
    if created:
        return

    if instance.tracker.has_changed("price") and price_has_changed(
        instance.tracker.previous("price"), instance.price
    ):
        event_logger.emit(
            f"Current price of component {event_logger.literal(instance.component.type)} "
            f"in plan {event_logger.literal(instance.plan.name)} has been updated.",
            event_type=EventType.MARKETPLACE_PLAN_COMPONENT_CURRENT_PRICE_UPDATED,
            event_context={
                "plan_component": instance,
                "old_value": instance.tracker.previous("price"),
                "new_value": Decimal(instance.price)
                if isinstance(instance.price, str)
                else instance.price,
            },
            scopes=get_plan_component_scopes(instance),
        )
    if instance.tracker.has_changed("future_price") and price_has_changed(
        instance.tracker.previous("future_price"), instance.future_price
    ):
        event_logger.emit(
            f"Future price of component {event_logger.literal(instance.component.type)} "
            f"in plan {event_logger.literal(instance.plan.name)} has been updated.",
            event_type=EventType.MARKETPLACE_PLAN_COMPONENT_FUTURE_PRICE_UPDATED,
            event_context={
                "plan_component": instance,
                "old_value": instance.tracker.previous("future_price"),
                "new_value": Decimal(instance.future_price)
                if isinstance(instance.future_price, str)
                else instance.future_price,
            },
            scopes=get_plan_component_scopes(instance),
        )
    if instance.tracker.has_changed("amount") and price_has_changed(
        instance.tracker.previous("amount"), instance.amount
    ):
        event_logger.emit(
            f"Quota of component {event_logger.literal(instance.component.type)} "
            f"in plan {event_logger.literal(instance.plan.name)} has been updated.",
            event_type=EventType.MARKETPLACE_PLAN_COMPONENT_QUOTA_UPDATED,
            event_context={
                "plan_component": instance,
                "old_value": instance.tracker.previous("amount"),
                "new_value": Decimal(instance.amount)
                if isinstance(instance.amount, str)
                else instance.amount,
            },
            scopes=get_plan_component_scopes(instance),
        )


def offering_component_has_been_created_or_updated(
    sender, instance: OfferingComponent, created=False, **kwargs
):
    """Log offering component creation and updates."""
    if created:
        event_logger.emit(
            f"Offering component {event_logger.literal(instance.name)} has been created.",
            event_type=EventType.MARKETPLACE_OFFERING_COMPONENT_CREATED,
            event_context={
                "offering_component": instance,
            },
            scopes=get_offering_component_scopes(instance),
        )
    else:
        changes = [
            f"{field}: {instance.tracker.previous(field)} -> {getattr(instance, field, None)}"
            for field in instance.tracker.changed()
        ]
        if changes:
            # The message is a format template, and a JSON field's value
            # (spending_limit_periods) prints with braces.
            diff = event_logger.literal(", ".join(changes))
            event_logger.emit(
                f"Offering component {event_logger.literal(instance.name)} has been updated. Details: {diff}.",
                event_type=EventType.MARKETPLACE_OFFERING_COMPONENT_UPDATED,
                event_context={
                    "offering_component": instance,
                },
                scopes=get_offering_component_scopes(instance),
            )


def offering_component_has_been_deleted(sender, instance: OfferingComponent, **kwargs):
    """Log offering component deletion."""
    event_logger.emit(
        f"Offering component {event_logger.literal(instance.name)} has been deleted.",
        event_type=EventType.MARKETPLACE_OFFERING_COMPONENT_DELETED,
        event_context={
            "offering_component": instance,
        },
        scopes=get_offering_component_scopes(instance),
    )


def plan_has_been_created_or_updated(sender, instance: Plan, created=False, **kwargs):
    """Log plan creation, update, and archiving events."""
    if created:
        event_logger.emit(
            f"Plan {event_logger.literal(instance.name)} has been created.",
            event_type=EventType.MARKETPLACE_PLAN_CREATED,
            event_context={
                "plan": instance,
            },
            scopes=get_plan_scopes(instance),
        )
    else:
        if instance.tracker.has_changed("archived"):
            event_logger.emit(
                f"Plan {event_logger.literal(instance.name)} has been archived.",
                event_type=EventType.MARKETPLACE_PLAN_ARCHIVED,
                event_context={
                    "plan": instance,
                },
                scopes=get_plan_scopes(instance),
            )
        else:
            excluded_fields = {"modified", "created"}
            changes = [
                f"{field}: {instance.tracker.previous(field)} -> {getattr(instance, field, None)}"
                for field in instance.tracker.changed()
                if field not in excluded_fields
            ]
            if changes:
                diff = event_logger.literal(", ".join(changes))
                event_logger.emit(
                    f"Plan {event_logger.literal(instance.name)} has been updated. Details: {diff}.",
                    event_type=EventType.MARKETPLACE_PLAN_UPDATED,
                    event_context={
                        "plan": instance,
                    },
                    scopes=get_plan_scopes(instance),
                )


def _summarize_offering_form_options_diff(old_value, new_value) -> str:
    old_options = (old_value or {}).get("options") or {}
    new_options = (new_value or {}).get("options") or {}
    old_order = (old_value or {}).get("order") or []
    new_order = (new_value or {}).get("order") or []

    parts = []
    added = sorted(set(new_options) - set(old_options))
    removed = sorted(set(old_options) - set(new_options))
    changed = sorted(
        key
        for key in set(old_options) & set(new_options)
        if old_options[key] != new_options[key]
    )
    if added:
        parts.append(f"added option keys: {', '.join(added)}")
    if removed:
        parts.append(f"removed option keys: {', '.join(removed)}")
    if changed:
        parts.append(f"changed option keys: {', '.join(changed)}")
    if old_order != new_order:
        parts.append("option order changed")
    return ". ".join(parts) + "." if parts else "No changes detected."


def offering_has_been_created_or_updated(
    sender, instance: Offering, created=False, **kwargs
):
    """Log offering creation and updates."""
    if created:
        event_logger.emit(
            "Offering has been created.",
            event_type=EventType.MARKETPLACE_OFFERING_CREATED,
            event_context={
                "offering": instance,
            },
            scopes=[instance, instance.customer],
        )
    else:
        if instance.tracker.has_changed("state"):
            event_logger.emit(
                "Offering state has been updated.",
                event_type=EventType.MARKETPLACE_OFFERING_UPDATED,
                event_context={
                    "offering": instance,
                    "old_value": models.Offering(
                        state=instance.tracker.previous("state")
                    ).get_state_display(),
                    "new_value": instance.get_state_display(),
                },
                scopes=[instance, instance.customer],
            )

        if instance.tracker.has_changed("options"):
            changes_summary = _summarize_offering_form_options_diff(
                instance.tracker.previous("options"), instance.options
            )
            event_logger.emit(
                f"Offering {event_logger.literal(instance.name)} order form options "
                f"have been updated. Details: {event_logger.literal(changes_summary)}",
                event_type=EventType.MARKETPLACE_OFFERING_OPTIONS_UPDATED,
                event_context={
                    "offering": instance,
                    "changes_summary": changes_summary,
                },
                scopes=[instance, instance.customer],
            )

        if instance.tracker.has_changed("resource_options"):
            changes_summary = _summarize_offering_form_options_diff(
                instance.tracker.previous("resource_options"),
                instance.resource_options,
            )
            event_logger.emit(
                f"Offering {event_logger.literal(instance.name)} resource report form "
                "options have been updated. "
                f"Details: {event_logger.literal(changes_summary)}",
                event_type=EventType.MARKETPLACE_OFFERING_RESOURCE_OPTIONS_UPDATED,
                event_context={
                    "offering": instance,
                    "changes_summary": changes_summary,
                },
                scopes=[instance, instance.customer],
            )


def log_terms_of_service_consent_granted(
    sender, instance: models.UserOfferingConsent, created=False, **kwargs
):
    """Log when a user grants consent to Terms of Service."""
    if not created:
        return
    event_logger.emit(
        "User {user_name} has accepted Terms of Service for offering {offering_name}, ToS version {version}.",
        event_type=EventType.TERMS_OF_SERVICE_CONSENT_GRANTED,
        event_context={
            "user": instance.user,
            "offering": instance.offering,
            "consent": instance,
            "version": instance.version,
            "user_name": instance.user.full_name or instance.user.username,
            "offering_name": instance.offering.name,
        },
        scopes=[instance.offering, instance.offering.customer],
    )


def log_terms_of_service_consent_revoked(
    sender, instance: models.UserOfferingConsent, created=False, **kwargs
):
    """Log when a user revokes consent to Terms of Service."""
    if created or not instance.tracker.has_changed("revocation_date"):
        return

    if instance.revocation_date is None:
        return

    event_logger.emit(
        "User {user_name} has revoked Terms of Service consent for offering {offering_name}, ToS version {version}.",
        event_type=EventType.TERMS_OF_SERVICE_CONSENT_REVOKED,
        event_context={
            "user": instance.user,
            "offering": instance.offering,
            "consent": instance,
            "version": instance.version,
            "user_name": instance.user.full_name or instance.user.username,
            "offering_name": instance.offering.name,
            "revocation_date": instance.revocation_date,
        },
        scopes=[instance.offering, instance.offering.customer],
    )


def notify_users_about_tos_update_signal(sender, instance, created, **kwargs):
    """Notify users when ToS is updated and requires re-consent."""

    if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
        return

    tos_config = instance

    if not tos_config.is_active or not tos_config.requires_reconsent:
        return

    if created:
        previous_tos = (
            models.OfferingTermsOfService.objects.filter(offering=tos_config.offering)
            .exclude(uuid=tos_config.uuid)
            .order_by("-created")
            .first()
        )
        old_version = previous_tos.version if previous_tos else ""
    elif "version" in tos_config.tracker.changed():
        old_version = tos_config.tracker.previous("version") or ""
    elif "is_active" in tos_config.tracker.changed():
        # An existing configuration was activated; the one it replaced is the
        # most recently modified other configuration of the offering.
        previous_tos = (
            models.OfferingTermsOfService.objects.filter(offering=tos_config.offering)
            .exclude(uuid=tos_config.uuid)
            .order_by("-modified")
            .first()
        )
        old_version = previous_tos.version if previous_tos else ""
    else:
        return
    new_version = tos_config.version

    transaction.on_commit(
        lambda: catalog_tasks.send_tos_reconsent_notification.delay(
            tos_config.offering.uuid, old_version, new_version
        )
    )


def notify_offering_user_about_tos_requirement(sender, instance, created, **kwargs):
    """Notify user about ToS requirement when OfferingUser is created."""

    if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
        return

    if not created:
        return

    offering_user = instance
    user = offering_user.user
    offering = offering_user.offering

    if user.is_staff or user.is_support:
        return

    if not offering.has_terms_of_service():
        return

    if not offering.plugin_options.get(
        "service_provider_can_create_offering_user", False
    ):
        return

    if offering.check_user_consent(user):
        return

    transaction.on_commit(
        lambda u=user.uuid, o=offering.uuid: (
            catalog_tasks.send_tos_consent_notification.delay(o, u)
        )
    )


def update_resource_scope_availability_on_offering_state_change(
    sender, instance: Offering, created=False, **kwargs
):
    if created:
        return

    offering = instance

    if not offering.tracker.has_changed("state"):
        return

    if offering.state == OfferingStates.UNAVAILABLE:
        can_be_managed = False
    elif offering.tracker.previous("state") == OfferingStates.UNAVAILABLE:
        can_be_managed = True
    else:
        return

    resources_tasks.update_resource_scope_availability.delay(
        offering.uuid.hex, can_be_managed
    )


def reconcile_offering_profile_on_roles_changed(
    sender, instance, action, pk_set, **kwargs
):
    """When OfferingProfile.roles M2M changes, schedule reconciliation
    across every offering bound to this profile."""
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    transaction.on_commit(
        lambda: catalog_tasks.reconcile_offering_profile_availabilities.delay(
            instance.id
        )
    )


def reconcile_offering_profile_on_offering_changed(sender, instance, **kwargs):
    """When an Offering is saved, schedule a reconciliation task. Cheap
    no-op when nothing has changed; covers profile FK changes without
    the fragility of FieldTracker post-save semantics."""
    transaction.on_commit(
        lambda: catalog_tasks.reconcile_offering_availabilities.delay(instance.id)
    )


def get_access_subnet_changes(instance):
    """Return {field: (old, new)} for fields that genuinely changed.

    The tracker reports the ``inet`` CidrAddressField as changed whenever it is
    assigned, because the stored value is an IPNetwork object while the incoming
    value is a string; comparing their string forms filters out such no-op
    diffs so the audit log only records real changes.
    """
    changes = {}
    for key, old_value in instance.tracker.changed().items():
        new_value = getattr(instance, key)
        if str(old_value) != str(new_value):
            changes[key] = (old_value, new_value)
    return changes


def log_access_subnet_offering_scope_save(sender, instance, created=False, **kwargs):
    """Log an access subnet gaining an offering scope.

    Only creation is interesting: the row carries nothing but the two foreign
    keys, so there is no field a later save could meaningfully change. Edits to
    the address or its description are logged against the subnet itself.
    """
    if not created:
        return
    event_logger.emit(
        f"Access subnet {event_logger.literal(instance.access_subnet)} now applies "
        f"to {event_logger.literal(instance.offering.name)}.",
        event_type=EventType.ACCESS_SUBNET_UPDATE_SUCCEEDED,
        event_context={"access_subnet": instance.access_subnet},
        scopes=[
            instance.access_subnet,
            instance.access_subnet.customer,
            instance.offering,
        ],
    )


def log_access_subnet_offering_scope_deletion(sender, instance, **kwargs):
    """Log an access subnet losing an offering scope."""
    event_logger.emit(
        f"Access subnet {event_logger.literal(instance.access_subnet)} no longer "
        f"applies to {event_logger.literal(instance.offering.name)}.",
        event_type=EventType.ACCESS_SUBNET_UPDATE_SUCCEEDED,
        event_context={"access_subnet": instance.access_subnet},
        scopes=[instance.access_subnet.customer, instance.offering],
    )


def log_offering_access_subnet_save(sender, instance, created=False, **kwargs):
    """Log offering default access subnet creation and updates."""
    if created:
        event_logger.emit(
            f"Offering access subnet {event_logger.literal(instance)} has been created.",
            event_type=EventType.OFFERING_ACCESS_SUBNET_CREATION_SUCCEEDED,
            event_context={"offering_access_subnet": instance},
            scopes=[instance, instance.offering, instance.offering.customer],
        )
        return

    # Reuse the shared change-detection helper: it only inspects the tracker.
    changes = get_access_subnet_changes(instance)
    if not changes:
        return
    changes_string = "Offering access subnet has been updated.\n"
    for key, (old_value, new_value) in changes.items():
        changes_string += (
            f"{key} has been changed from '{event_logger.literal(old_value)}' "
            f"to '{event_logger.literal(new_value)}'. "
        )
    event_logger.emit(
        changes_string,
        event_type=EventType.OFFERING_ACCESS_SUBNET_UPDATE_SUCCEEDED,
        event_context={"offering_access_subnet": instance},
        scopes=[instance, instance.offering, instance.offering.customer],
    )


def log_offering_access_subnet_deletion(sender, instance, **kwargs):
    """Log successful offering default access subnet deletion."""
    event_logger.emit(
        f"Offering access subnet {event_logger.literal(instance)} has been deleted.",
        event_type=EventType.OFFERING_ACCESS_SUBNET_DELETION_SUCCEEDED,
        event_context={"offering_access_subnet": instance},
        scopes=[instance.offering, instance.offering.customer],
    )
