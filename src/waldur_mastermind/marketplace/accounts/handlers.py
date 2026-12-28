import logging

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q

from waldur_core.checklist import models as checklist_models
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_core.structure.models import Customer, Project
from waldur_core.users.scim import tasks as scim_tasks
from waldur_core.users.settings_groups import ScimPushSettings
from waldur_mastermind.marketplace import utils
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import (
    service_accounts as accounts_service_accounts,
)
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts.models import (
    CustomerServiceAccount,
    OfferingUser,
    ProjectServiceAccount,
    RobotAccount,
)
from waldur_mastermind.marketplace.accounts.options import OfferingUserPluginOptions
from waldur_mastermind.marketplace.accounts.tasks import (
    remove_users_from_robot_accounts_on_permission_loss,
)
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_mastermind.marketplace.enums import (
    OFFERING_USER_ALLOWED_OFFERING_TYPES,
    AccountSettingSources,
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
    ServiceAccountState,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.resources.models import Resource

logger = logging.getLogger(__name__)


ROBOT_ACCOUNT_TYPE = "Robot account"

SERVICE_ACCOUNT_TYPE = "Service account"


def _schedule_service_accounts_closing(model, service_accounts):
    # The project/customer delete is atomic and this runs inside it, so the
    # backend is called only once the delete has committed: closing inline,
    # a rollback restored accounts the backend had already closed as OK,
    # and nothing closed them again. The rows are captured now
    # because a hard delete CASCADEs them away before the task runs.
    accounts = accounts_service_accounts.service_account_close_payload(service_accounts)
    if not accounts:
        return
    transaction.on_commit(
        lambda: accounts_tasks.close_service_accounts_task.delay(
            model.__name__, accounts
        )
    )


def close_service_accounts_on_project_deletion(sender, instance: Project, **kwargs):
    """Close service accounts associated with a project when the project is deleted."""
    _schedule_service_accounts_closing(
        accounts_models.ProjectServiceAccount,
        accounts_models.ProjectServiceAccount.objects.filter(project=instance),
    )


def close_customer_service_accounts_on_customer_deletion(
    sender, instance: Customer, **kwargs
):
    """Close service accounts associated with a customer when the customer is deleted."""
    _schedule_service_accounts_closing(
        accounts_models.CustomerServiceAccount,
        accounts_models.CustomerServiceAccount.objects.filter(customer=instance),
    )


def clear_account_creation_failure(
    sender, instance: OfferingUser, created=False, **kwargs
):
    """An account that exists is no longer missing: drop why it was."""
    if created:
        accounts_utils.clear_account_failure(instance.user, instance.offering)


def log_offering_user_created(sender, instance: OfferingUser, created=False, **kwargs):
    """Log offering user creation."""
    if not created:
        return
    event_logger.emit(
        f"Account for user {event_logger.literal(instance.user.username)} in offering "
        f"{event_logger.literal(instance.offering.name)} has been created.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_CREATED,
        event_context={"offering_user": instance},
        scopes=[instance.offering, instance.offering.customer],
    )


def log_offering_user_deleted(sender, instance: OfferingUser, **kwargs):
    """Log offering user deletion."""
    event_logger.emit(
        f"Account for user {event_logger.literal(instance.user.username)} in offering "
        f"{event_logger.literal(instance.offering.name)} has been deleted.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_DELETED,
        event_context={"offering_user": instance},
        scopes=[instance.offering, instance.offering.customer],
    )


def log_offering_user_fields_updated(
    sender, instance: OfferingUser, created=False, **kwargs
):
    if created:
        return

    tracked_fields = (
        "username",
        "runtime_state",
        "service_provider_comment",
        "service_provider_comment_url",
    )
    changed_fields = [
        field for field in tracked_fields if instance.tracker.has_changed(field)
    ]
    if not changed_fields:
        return

    event_context = {
        "offering_user_uuid": instance.uuid.hex,
        "changed_fields": changed_fields,
        "offering": instance.offering,
        "affected_user": instance.user,
    }
    for field in changed_fields:
        event_context[f"old_{field}"] = instance.tracker.previous(field) or ""
        event_context[f"new_{field}"] = getattr(instance, field) or ""

    event_logger.emit(
        "Offering user fields changed for {offering_user_uuid}.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
        event_context=event_context,
        scopes=[instance.offering, instance.offering.customer],
    )


def create_offering_user_checklist_completions(
    sender, instance: OfferingUser, created=False, **kwargs
):
    """Create checklist completions for OfferingUser when created."""
    if not created:
        return

    offering_user = instance
    offering = offering_user.offering

    # Get compliance checklist associated with the offering
    checklist = offering.compliance_checklist

    if not checklist:
        logger.debug(
            "No compliance checklist configured for offering %s",
            offering.name,
        )
        return

    # Get content type for OfferingUser
    offering_user_content_type = ContentType.objects.get_for_model(OfferingUser)

    # Create a ChecklistCompletion for the checklist
    try:
        checklist_models.ChecklistCompletion.objects.create(
            scope_content_type=offering_user_content_type,
            scope_object_id=offering_user.id,
            checklist=checklist,
        )
        logger.info(
            "Created checklist completion for %s, checklist: %s",
            offering_user,
            checklist.name,
        )
    except Exception as e:
        logger.error(
            "Failed to create checklist completion for %s, checklist: %s. Error: %s",
            offering_user,
            checklist.name,
            e,
        )


def create_checklist_completions_for_existing_users(
    event: catalog_events.OfferingComplianceChecklistChanged,
):
    """Manage checklist completions for existing OfferingUsers when compliance changes.

    Subscribed in the transaction to
    ``catalog.events.OfferingComplianceChecklistChanged``. New offerings are
    handled by the OfferingUser creation handler.
    """
    offering = event.offering
    old_checklist_id = event.previous_checklist_id
    new_checklist = offering.compliance_checklist

    # Handle different scenarios
    if old_checklist_id is None and new_checklist is not None:
        # Adding compliance checklist (None → checklist)
        accounts_tasks.create_checklist_completions_for_offering_users.delay(
            offering_id=offering.id, checklist_id=new_checklist.id
        )
        logger.info(
            "Queued background task to create checklist completions for offering %s with checklist %s",
            offering.name,
            new_checklist.name,
        )

    elif old_checklist_id is not None and new_checklist is None:
        # Removing compliance checklist (checklist → None)
        accounts_tasks.remove_checklist_completions_for_offering_users.delay(
            offering_id=offering.id, checklist_id=old_checklist_id
        )
        logger.info(
            "Queued background task to remove checklist completions for offering %s with old checklist %s",
            offering.name,
            f"Checklist ID {old_checklist_id}",
        )

    elif old_checklist_id is not None and new_checklist is not None:
        new_checklist_id = new_checklist.id

        if old_checklist_id != new_checklist_id:
            # Changing checklist (checklist_A → checklist_B)
            accounts_tasks.replace_checklist_completions_for_offering_users.delay(
                offering_id=offering.id,
                old_checklist_id=old_checklist_id,
                new_checklist_id=new_checklist_id,
            )
            logger.info(
                "Queued background task to replace checklist completions for offering %s: %s → %s",
                offering.name,
                f"Checklist ID {old_checklist_id}",
                new_checklist.name,
            )


def delete_offering_user_checklist_completions(
    sender, instance: OfferingUser, **kwargs
):
    """Delete related checklist completions when OfferingUser is deleted."""
    offering_user = instance
    offering_user_content_type = ContentType.objects.get_for_model(OfferingUser)

    # Delete all related checklist completions
    deleted_count = checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=offering_user_content_type,
        scope_object_id=offering_user.id,
    ).delete()[0]

    if deleted_count > 0:
        logger.info(
            "Deleted %d checklist completion(s) for %s",
            deleted_count,
            offering_user,
        )


def generate_changes_string(changed_dict, instance, account_type):
    changes_string = ""
    if "username" in changed_dict:
        changes_string += (
            f"{account_type} {changed_dict['username']} has been updated. "
        )
    else:
        changes_string += f"{account_type} {instance.username} has been updated. "
    for key in changed_dict:
        if key == "state":
            old_state = type(instance)(state=changed_dict[key]).get_state_display()
            new_state = instance.get_state_display()
            change_string = f"{account_type} '{instance.username}' state changed from '{old_state}' to '{new_state}'."
        else:
            change_string = f"{key} had changed from {changed_dict[key]} to {getattr(instance, key)}. "
        changes_string += change_string
    return changes_string


def log_service_account_created_or_updated(
    sender,
    instance: ProjectServiceAccount | CustomerServiceAccount,
    created=False,
    update_fields=None,
    **kwargs,
):
    """Log service account creation, updates and closing."""
    if created:
        event_logger.emit(
            "Service account {service_account_username} has been created.",
            event_type=EventType.SERVICE_ACCOUNT_CREATED,
            event_context={"service_account": instance},
            scopes=[instance, instance.scope],
        )
        return

    # A failed update saves only the ERRED state, while the instance still
    # holds the new email and description, which were not stored.
    changed = {
        field: previous
        for field, previous in instance.tracker.changed().items()
        if update_fields is None or field in update_fields
    }
    if not changed:
        return

    if "state" in changed and instance.state == ServiceAccountState.CLOSED:
        # What deleting an account through the API does: the row stays, but
        # the API no longer shows it.
        event_logger.emit(
            "Service account {service_account_username} has been closed.",
            event_type=EventType.SERVICE_ACCOUNT_DELETED,
            event_context={"service_account": instance},
            scopes=[instance, instance.scope],
        )
        return

    changed_string = generate_changes_string(changed, instance, SERVICE_ACCOUNT_TYPE)
    event_logger.emit(
        event_logger.literal(changed_string),
        event_type=EventType.SERVICE_ACCOUNT_UPDATED,
        event_context={"service_account": instance},
        scopes=[instance, instance.scope],
    )


def log_service_account_deleted(
    sender, instance: ProjectServiceAccount | CustomerServiceAccount, **kwargs
):
    """Log deletion of a service account that was not closed before."""
    if instance.state == ServiceAccountState.CLOSED:
        # Logged when it was closed.
        return
    try:
        scope = instance.scope
    except ObjectDoesNotExist:
        # Deleted together with its project or customer, whose row can go
        # first: the foreign key is nullable, so Django does not order them.
        scope = None
    event_logger.emit(
        "Service account {service_account_username} has been deleted.",
        event_type=EventType.SERVICE_ACCOUNT_DELETED,
        event_context={"service_account": instance},
        scopes=[instance, scope],
    )


def log_resource_robot_account_created_or_updated(
    sender, instance: RobotAccount, created=False, **kwargs
):
    """Log resource robot account creation and updates."""
    if not created:
        changed_string = generate_changes_string(
            instance.tracker.changed(), instance, ROBOT_ACCOUNT_TYPE
        )
        event_logger.emit(
            event_logger.literal(changed_string),
            event_type=EventType.RESOURCE_ROBOT_ACCOUNT_UPDATED,
            event_context={"robot_account": instance},
            scopes=[instance, instance.resource],
        )
        return
    event_logger.emit(
        "Robot account {robot_account_username} has been created.",
        event_type=EventType.RESOURCE_ROBOT_ACCOUNT_CREATED,
        event_context={"robot_account": instance},
        scopes=[instance, instance.resource],
    )


def log_resource_robot_account_deleted(sender, instance: RobotAccount, **kwargs):
    """Log resource robot account deletion."""
    event_logger.emit(
        "Robot account {robot_account_username} has been deleted.",
        event_type=EventType.RESOURCE_ROBOT_ACCOUNT_DELETED,
        event_context={"robot_account": instance},
        scopes=[instance, instance.resource],
    )


def create_offering_users_when_project_role_granted(sender, instance, **kwargs):
    """Schedule task to create or restore offering users when project role is granted."""
    if not isinstance(instance.scope, structure_models.Project):
        return
    project = instance.scope
    user = instance.user
    # Schedule task after transaction commits to avoid heavy queries in transaction
    transaction.on_commit(
        lambda: accounts_tasks.create_or_restore_offering_users_for_user.delay(
            user.uuid.hex, project.uuid.hex
        )
    )


def request_offering_user_deletion_when_project_access_lost(sender, instance, **kwargs):
    """Schedule task to request offering user deletion when project access is lost."""
    if not isinstance(instance.scope, structure_models.Project):
        return
    user = instance.user
    transaction.on_commit(
        lambda: accounts_tasks.request_offering_user_deletion_for_user.delay(
            user.uuid.hex
        )
    )


def _may_create_offering_users(resource: Resource) -> bool:
    offering = resource.offering
    if offering.type not in OFFERING_USER_ALLOWED_OFFERING_TYPES:
        logger.info(
            "The offering %s does not support offering users feature.", offering
        )
        return False

    if not OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user:
        logger.info(
            "It is not allowed to create users for current offering %s.", offering
        )
        return False
    return True


def create_offering_user_for_new_resource(event: orders_events.ResourceProvisioned):
    """Have Celery create or restore the project's offering users once a create
    or restore order succeeded. Subscribed on commit; creating or restoring
    them twice leaves the same users."""
    resource = event.resource
    if _may_create_offering_users(resource):
        accounts_tasks.create_or_restore_offering_users_for_project.delay(
            resource.project.uuid.hex
        )


def create_offering_users_when_resource_recovers(
    sender, instance: Resource, created=False, **kwargs
):
    """Create the accounts of members added while the resource was not OK.

    Only an OK resource (or one whose create order is approved) gets accounts,
    so a member added while it was ERRED or UPDATING gets none, and its return
    to OK is the only moment to catch up. Reaching OK from CREATING is left to
    ``orders.events.ResourceProvisioned`` (:func:`create_offering_user_for_new_resource`).
    """
    if created or not instance.tracker.has_changed("state"):
        return
    if instance.state != ResourceStates.OK:
        return
    if instance.tracker.previous("state") == ResourceStates.CREATING:
        return
    if not _may_create_offering_users(instance):
        return
    project_uuid = instance.project.uuid.hex
    transaction.on_commit(
        lambda: accounts_tasks.create_or_restore_offering_users_for_project.delay(
            project_uuid
        )
    )


def create_offering_users_if_order_is_valid(
    sender, instance: Order, created=False, **kwargs
):
    """Create offering users for all project members when order reaches PENDING_PROVIDER or EXECUTING."""
    order = instance
    if not order.tracker.has_changed("state"):
        return
    if order.state not in [OrderStates.PENDING_PROVIDER, OrderStates.EXECUTING]:
        return
    if order.type != OrderTypes.CREATE:
        return

    offering = order.resource.offering
    if offering.type not in OFFERING_USER_ALLOWED_OFFERING_TYPES:
        return
    if not OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user:
        return

    project = order.project
    transaction.on_commit(
        lambda: accounts_tasks.create_or_restore_offering_users_for_project.delay(
            project.uuid.hex
        )
    )


def update_offering_user_username_after_offering_settings_change(
    event: catalog_events.OfferingPluginOptionsChanged,
):
    """
    Update offering user usernames after offering settings change.

    Subscribed in the transaction to
    ``catalog.events.OfferingPluginOptionsChanged``: the plugin options may
    change the username generation policy. It updates usernames for all
    OfferingUsers associated with the offering.

    Important: We call save() without update_fields to ensure state transition logic runs
    when username changes from empty to a valid value.
    """
    offering = event.offering

    if offering.type not in OFFERING_USER_ALLOWED_OFFERING_TYPES:
        return

    # Compared as resolved, so dropping an option the provider already sets to
    # the same value is not a change, and dropping one it sets differently is.
    old_plugin_options = event.previous_plugin_options
    old_settings = _username_settings(offering, plugin_options=old_plugin_options)
    if old_settings == _username_settings(offering):
        return

    _regenerate_offering_usernames(offering, "offering plugin_options change")


def create_offering_users_when_allowed(
    event: catalog_events.OfferingPluginOptionsChanged,
):
    """Create the accounts an offering could not create until now.

    Subscribed on commit to ``catalog.events.OfferingPluginOptionsChanged``.
    Offering users are created when a project member gets a role or a project
    gets a resource, and only while service_provider_can_create_offering_user
    is on. Turned on later, it would otherwise leave every member of a project
    that already has a resource without an account until one of those happens.
    """
    offering = event.offering

    if offering.type not in OFFERING_USER_ALLOWED_OFFERING_TYPES:
        return

    was_enabled = OfferingUserPluginOptions.from_dict(
        event.previous_plugin_options
    ).service_provider_can_create_offering_user
    is_enabled = OfferingUserPluginOptions.of(
        offering
    ).service_provider_can_create_offering_user
    if was_enabled or not is_enabled:
        return

    accounts_tasks.create_offering_users_for_offering.delay(offering.uuid.hex)


#: Account settings a generated username depends on.
USERNAME_ACCOUNT_SETTINGS = ("username_generation_policy", "username_anonymized_prefix")


def update_offering_user_username_after_provider_settings_change(
    sender, instance: catalog_models.ServiceProvider, created=False, **kwargs
):
    """Regenerate usernames on the provider's offerings that inherit a changed setting.

    An offering that sets the changed setting itself is unaffected by the
    provider value, so its usernames are left alone.
    """
    if created:
        return

    provider = instance
    if not provider.tracker.has_changed("account_options"):
        return
    previous_options = provider.tracker.previous("account_options") or {}
    current_options = provider.account_options or {}
    changed = {
        name
        for name in USERNAME_ACCOUNT_SETTINGS
        if previous_options.get(name) != current_options.get(name)
    }
    if not changed:
        return

    offerings = catalog_models.Offering.objects.filter(
        customer_id=provider.customer_id,
        type__in=OFFERING_USER_ALLOWED_OFFERING_TYPES,
    ).select_related("customer__serviceprovider")
    for offering in offerings:
        old_values = {}
        for name in USERNAME_ACCOUNT_SETTINGS:
            value, source = offering.resolve_account_setting_with_source(name)
            if name in changed and source != AccountSettingSources.OFFERING:
                value = (
                    previous_options.get(name)
                    or catalog_models.Offering.ACCOUNT_SETTING_DEFAULTS[name]
                )
            old_values[name] = value
        if _username_settings_from(old_values) == _username_settings(offering):
            continue
        _regenerate_offering_usernames(offering, "service provider settings change")


def _username_settings_from(values: dict) -> tuple:
    """The part of ``values`` that changes a generated username.

    The anonymized prefix counts only under the anonymized policy; under any
    other policy it is not part of the name.
    """
    policy = values["username_generation_policy"]
    if policy == utils.UsernameGenerationPolicy.ANONYMIZED:
        return policy, values["username_anonymized_prefix"]
    return policy, None


def _username_settings(offering: catalog_models.Offering, plugin_options=None) -> tuple:
    return _username_settings_from(
        {
            name: offering.resolve_account_setting_with_source(
                name, plugin_options=plugin_options
            )[0]
            for name in USERNAME_ACCOUNT_SETTINGS
        }
    )


def _regenerate_offering_usernames(offering: catalog_models.Offering, trigger: str):
    offering_users = accounts_models.OfferingUser.objects.filter(
        offering=offering,
        state__in=[
            OfferingUserStates.CREATION_REQUESTED,
            OfferingUserStates.CREATING,
            OfferingUserStates.OK,
        ],
        # A backed account's username is owned by its provider account and
        # refreshed by propagation; writing it here is refused.
        service_provider_account__isnull=True,
    )

    for offering_user in offering_users:
        new_username = accounts_utils.generate_username(
            offering_user.user, offering, offering_user
        )
        old_username = offering_user.username
        logger.info(
            "OfferingUser username refresh after %s: offering_user_uuid=%s offering_uuid=%s old_username=%r new_username=%r affected_user_uuid=%s",
            trigger,
            offering_user.uuid.hex,
            offering.uuid.hex,
            old_username,
            new_username,
            offering_user.user.uuid.hex,
        )
        offering_user.username = new_username

        accounts_utils.setup_linux_related_data(offering_user, offering)
        # Call save() without update_fields to trigger state transition logic in OfferingUser.save()
        # This ensures state is updated from CREATION_REQUESTED to OK when username becomes available
        offering_user.save()


def update_offering_user_username_after_user_change(sender, instance: User, **kwargs):
    """
    Set new username for offering users after site_username in user details has been changed.

    This handler is triggered when user.details changes, specifically when site_username
    is updated for users using identity claim username generation policy.

    Important: We call save() without update_fields to ensure state transition logic runs
    when username changes from empty to a valid value.
    """
    user = instance

    # Update username for offering users only if site_username has been changed
    if not user.tracker.has_changed("details"):
        return
    details = user.details if isinstance(user.details, dict) else {}
    if not details.get("site_username"):
        return

    # The policy may be set on the offering or defaulted by its provider, and
    # resolve_account_setting is Python-side, so the filter selects a superset
    # -- either names it -- and the loop confirms per row. A plain filter on
    # plugin_options would miss every offering that inherits the policy from
    # its provider, which is the gap provider account options introduced.
    policy = utils.UsernameGenerationPolicy.IDENTITY_CLAIM
    offering_users = accounts_models.OfferingUser.objects.filter(
        Q(offering__plugin_options__username_generation_policy=policy)
        | Q(
            offering__customer__serviceprovider__account_options__username_generation_policy=policy
        ),
        user=user,
        offering__type__in=OFFERING_USER_ALLOWED_OFFERING_TYPES,
        # A backed account's username is owned by its provider account and
        # refreshed by propagation; writing it here is refused.
        service_provider_account__isnull=True,
    ).select_related("offering__customer__serviceprovider")

    for offering_user in offering_users:
        offering = offering_user.offering
        if offering.resolve_account_setting("username_generation_policy") != policy:
            # The offering overrides its provider with a different policy.
            continue
        old_username = offering_user.username
        new_username = accounts_utils.generate_username(user, offering)
        logger.info(
            "OfferingUser username refresh after user.details change: offering_user_uuid=%s offering_uuid=%s old_username=%r new_username=%r affected_user_uuid=%s",
            offering_user.uuid.hex,
            offering.uuid.hex,
            old_username,
            new_username,
            user.uuid.hex,
        )
        offering_user.username = new_username

        accounts_utils.setup_linux_related_data(offering_user, offering)
        # Call save() without update_fields to trigger state transition logic in OfferingUser.save()
        # This ensures state is updated from CREATION_REQUESTED to OK when username becomes available
        offering_user.save()


def close_course_accounts_after_project_removal(
    sender, instance: structure_models.Project, **kwargs
):
    # The mock closes them too, as the nightly reconcile would otherwise.
    if not accounts_service_accounts.account_closing_enabled("course"):
        return

    # Project.delete() defaults to a soft delete, but soft=False (Customer.delete()
    # hard-deleting every project once none remain active, or the admin's
    # "hard-delete soft-deleted projects" action) does a real DB delete, and
    # CourseAccount.project is CASCADE - the row would be gone by the time a task
    # re-read it by uuid. So the account's uuid/username/user_id are captured here,
    # before the delete completes, and handed to the task instead of re-queried.
    #
    # Closing runs in a task rather than inline here because it calls a
    # third-party API per account: looping synchronously blocked whichever
    # caller triggered the deletion (an unrelated order state-transition
    # request, in one observed case) on that backend's latency, with no
    # bound on the outbound call. Batching every account from this project
    # into one task (rather than one task per account) also means the API
    # token is fetched once per project instead of once per account - and
    # that fetch only ever happens inside the task, never here, so it can't
    # reintroduce the same blocking-call-in-a-request problem for the
    # synchronous hard-delete callers above.
    payload = accounts_service_accounts.course_account_close_payload(
        accounts_models.CourseAccount.objects.filter(project=instance)
    )
    if not payload:
        return
    transaction.on_commit(
        lambda: accounts_tasks.close_course_accounts_task.delay(payload)
    )


def trigger_scim_sync_on_login_nodes_change(
    sender, instance: Offering, created=False, **kwargs
):
    """Sync SCIM entitlements when an offering's login-node list changes.

    ``plugin_options`` is tracked as a whole, so this compares
    ``scim_login_nodes`` itself. Any other plugin-option edit leaves the
    list alone and does not sync.
    """
    push = ScimPushSettings.load()
    if not push.membership_sync_enabled or not push.is_configured:
        return

    if not scim_tasks.offering_enables_scim_entitlements(instance):
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "plugin_options" not in update_fields:
        return

    current = scim_tasks.get_scim_login_nodes(instance)
    if created:
        if not current:
            return
    else:
        if not instance.tracker.has_changed("plugin_options"):
            return
        previous = scim_tasks.get_scim_login_nodes(
            instance, instance.tracker.previous("plugin_options") or {}
        )
        if previous == current:
            return

    offering_uuid = instance.uuid.hex
    transaction.on_commit(
        lambda: scim_tasks.sync_users_for_offering_endpoint.delay(offering_uuid)
    )


def trigger_scim_sync_on_offering_user_ok(
    sender, instance: OfferingUser, created=False, **kwargs
):
    """Trigger SCIM entitlements synchronization when OfferingUser transitions to OK with username."""
    push = ScimPushSettings.load()
    if not push.membership_sync_enabled or not push.is_configured:
        return

    if not scim_tasks.offering_enables_scim_entitlements(instance.offering):
        return

    if created or not instance.tracker.has_changed("state"):
        return

    if instance.state != OfferingUserStates.OK or not instance.username:
        return

    transaction.on_commit(
        lambda: scim_tasks.sync_user_entitlements.delay(instance.user.uuid.hex)
    )


def trigger_scim_sync_on_resource_ok(
    sender, instance: Resource, created=False, **kwargs
):
    """Trigger SCIM entitlements synchronization when resource transitions to OK."""
    push = ScimPushSettings.load()
    if not push.membership_sync_enabled or not push.is_configured:
        return

    if not scim_tasks.offering_enables_scim_entitlements(instance.offering):
        return

    if created or not instance.tracker.has_changed("state"):
        return

    if instance.state != ResourceStates.OK:
        return

    transaction.on_commit(
        lambda: scim_tasks.sync_users_for_offering_endpoint.delay(
            instance.offering.uuid.hex
        )
    )


def handle_user_role_revoked(
    sender, instance, current_user=None, reason=None, **kwargs
):
    """
    Handle user role revocation by removing users from robot accounts
    when they lose project membership.

    Args:
        sender: The model class that sent the signal
        instance: The UserRole instance that was revoked
        current_user: User who performed the revocation (optional)
        reason: Reason for revocation (optional)
        **kwargs: Additional keyword arguments
    """
    logger.info(
        f"Processing role revocation for user {instance.user} in scope {instance.scope}"
    )

    # Schedule the task to remove users from robot accounts
    # We use a Celery task to avoid blocking the signal handler
    # and to ensure proper transaction handling
    transaction.on_commit(
        lambda: remove_users_from_robot_accounts_on_permission_loss.delay(instance.id)
    )


def purge_offering_role_groups_on_scope_delete(sender, instance, **kwargs):
    """Drop OfferingRoleGroup rows that pointed at a now-deleted scope.

    The scope is a Resource or ResourceProject; both are referenced via
    a GenericForeignKey on OfferingRoleGroup, so cascade-delete from
    Django ORM does NOT fire automatically. Without this handler the
    rows would dangle and the gid allocator would skip those numbers
    forever.
    """
    ct = ContentType.objects.get_for_model(sender)
    accounts_models.OfferingRoleGroup.objects.filter(
        content_type=ct, object_id=instance.pk
    ).delete()
