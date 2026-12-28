import logging

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import signals
from django.template import Context, Template
from django.utils.timezone import now
from rest_framework.exceptions import ValidationError

from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReviewStates
from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.utils import RoleChange
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.models import (
    Offering,
)
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_mastermind.marketplace.resources.settings_groups import (
    ResourceNotificationSettings,
)
from waldur_mastermind.marketplace.usage import handlers as usage_handlers
from waldur_mastermind.marketplace.usage import models as usage_models

logger = logging.getLogger(__name__)


def log_resource_events(sender, instance: Resource, created=False, **kwargs):
    """Log resource creation request events."""
    resource = instance
    # Skip logging for imported resource
    if created and instance.state == ResourceStates.CREATING:
        event_logger.emit(
            "Resource {resource_name} creation has been requested.",
            event_type=EventType.MARKETPLACE_RESOURCE_CREATE_REQUESTED,
            event_context={"resource": resource},
            scopes=resources_log.get_resource_scopes(resource),
        )


def init_resource_parent(sender, instance: Resource, created=False, **kwargs):
    """Initialize the parent resource for a newly created resource."""
    if not created or instance.tracker.has_changed("parent_id"):
        return

    resource: resources_models.Resource = instance
    try:
        service = resource.offering.scope
    except AttributeError:
        # Skipping support offering
        return

    if isinstance(service, structure_models.BaseResource):
        base_resource = service
    elif not isinstance(service, structure_models.ServiceSettings):
        return
    else:
        base_resource = service.scope

        if not isinstance(base_resource, structure_models.BaseResource):
            return

    try:
        parent_resource = resources_models.Resource.objects.get(scope=base_resource)
    except resources_models.Resource.DoesNotExist:
        return

    resource.parent = parent_resource
    resource.save(update_fields=["parent"])


def _release_and_signal_grace(resources):
    """Lift a grace pause, then open or close the grace signal for what remains."""
    resource_ids = list(resources.values_list("pk", flat=True))
    if not resource_ids:
        return
    fresh = resources_models.Resource.objects.filter(
        pk__in=resource_ids
    ).select_related("offering", "offering__customer", "project", "project__customer")
    resources_utils.release_project_grace_pauses(fresh)
    for resource in fresh.exclude(state=ResourceStates.TERMINATED):
        resources_utils.sync_grace_period_signal(resource)


def release_grace_pauses_when_project_end_date_changes(
    sender, instance: structure_models.Project, created=False, **kwargs
):
    """Lift grace-period pauses once a project's end date moves it out of the grace period.

    Only the end date can do that: a changed grace period length either keeps
    the project in grace or lets it expire, and expired projects keep their
    resources paused until they are terminated. The same save opens or closes
    the grace signal, so a provider hears it without waiting for the daily task.
    """
    if created or not instance.tracker.has_changed("end_date"):
        return
    project_id = instance.pk
    transaction.on_commit(
        lambda: _release_and_signal_grace(
            resources_models.Resource.objects.filter(project_id=project_id)
        )
    )


def release_end_date_pause_when_resource_end_date_changes(
    sender, instance: resources_models.Resource, created=False, **kwargs
):
    """Lift the end-date pause once a resource's own end date is moved past today.

    The daily end-date task would lift it too, but only on its next run. The
    grace signal follows the same save.
    """
    if created or not instance.tracker.has_changed("end_date"):
        return
    resource_id = instance.pk
    transaction.on_commit(
        lambda: _release_and_signal_grace(
            resources_models.Resource.objects.filter(pk=resource_id)
        )
    )


def _create_resource_plan_period(resource: resources_models.Resource) -> None:
    resources_models.ResourcePlanPeriod.objects.create(
        resource=resource,
        plan=resource.plan,
        start=now(),
        end=None,
    )


def _close_resource_plan_period(resource: resources_models.Resource) -> None:
    resources_models.ResourcePlanPeriod.objects.filter(
        resource=resource,
        plan=resource.plan,
        end=None,
    ).update(end=now())


def maintain_resource_plan_periods(event: resource_events.ResourceLifecycleEvent):
    """Keep a resource's plan periods in step with its lifecycle, from the
    same events billing follows, so that the two cannot drift apart."""
    if isinstance(event, resource_events.ResourceActivated):
        open_resource_plan_period_on_activation(event.resource)
    elif isinstance(event, resource_events.ResourceTerminated):
        close_resource_plan_period_on_termination(event.resource)
    elif isinstance(event, resource_events.ResourcePlanChanged):
        switch_resource_plan_period_on_plan_change(event.resource, event.old_plan_id)


def open_resource_plan_period_on_activation(resource: Resource):
    """Open a plan period when the resource goes into service.

    Skipped when one is open already: a plan switch made while the resource
    was being created opens one too.
    """
    if not resource.plan or resource.has_open_plan_period():
        return
    _create_resource_plan_period(resource)


def close_resource_plan_period_on_termination(resource: Resource):
    if not resource.plan:
        return
    _close_resource_plan_period(resource)


def soft_delete_resource_projects_when_resource_is_terminated(
    sender, instance: Resource, created=False, **kwargs
):
    """Cascade Resource → TERMINATED into a soft-delete of its child ResourceProjects.

    System-driven, so removed_by stays None to distinguish from user-initiated
    deletions in the audit trail.
    """
    if created:
        return
    if not instance.tracker.has_changed("state"):
        return
    if instance.state != ResourceStates.TERMINATED:
        return
    # A reverse relation from a later context, so the model does not declare it.
    for resource_project in instance.projects.filter(is_removed=False):  # ty: ignore[missing-attribute]
        resource_project.delete(soft=True, terminated_by=None)


def switch_resource_plan_period_on_plan_change(
    resource: Resource, previous_plan_id: int | None
):
    """Close the period of the plan the resource left and open one for its new
    plan."""
    if previous_plan_id:
        resources_models.ResourcePlanPeriod.objects.filter(
            resource=resource,
            plan_id=previous_plan_id,
            end=None,
        ).update(end=now())

    if resource.plan:
        _create_resource_plan_period(resource)

    # Hourly usage accumulates "current value × hours since the last poll".
    # Restart that clock at the switch so the first poll under the new plan
    # counts only the hours that belong to it.
    usage_models.ComponentUsagePollRecord.objects.filter(resource=resource).update(
        last_poll_time=now()
    )


def change_order_state(sender, instance, created=False, **kwargs):
    """Change the state of an order based on resource state changes."""
    if created or not instance.tracker.has_changed("state"):
        return

    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.warning(
            "Skipping resource state synchronization "
            "because marketplace resource is not found. "
            "Resource ID: %s",
            core_utils.serialize_instance(instance),
        )
    else:
        orders_services.sync_resource_state(instance, resource)


def terminate_resource(sender, instance, **kwargs):
    """Terminate a resource."""
    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping terminate for resource "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            core_utils.serialize_instance(instance),
        )
    else:
        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.TERMINATE
        )


def connect_resource_handlers(*resources):
    for index, model in enumerate(resources):
        suffix = f"{index}_{model.__class__}"

        signals.post_save.connect(
            change_order_state,
            sender=model,
            dispatch_uid="waldur_mastermind.marketplace.change_order_state_%s" % suffix,
        )

        signals.pre_delete.connect(
            terminate_resource,
            sender=model,
            dispatch_uid="waldur_mastermind.marketplace.terminate_resource_%s" % suffix,
        )


def synchronize_resource_metadata_on_save(sender, instance, created=False, **kwargs):
    """Synchronize resource metadata on save."""
    fields = {
        "action",
        "action_details",
        "state",
        "runtime_state",
        "name",
        "backend_id",
    }
    if not created and not set(instance.tracker.changed()) & fields:
        return

    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack resource "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            instance.id,
        )
        return

    resources_utils.import_resource_metadata(resource)


def synchronize_resource_metadata_on_delete(sender, instance, **kwargs):
    """Synchronize resource metadata on delete."""
    try:
        resource = resources_models.Resource.objects.get(scope=instance)
    except ObjectDoesNotExist:
        logger.debug(
            "Skipping resource synchronization for OpenStack resource "
            "because marketplace resource does not exist. "
            "Resource ID: %s",
            instance.id,
        )
        return
    resource.backend_metadata = {"state": "Deleted"}
    resource.save()


def connect_resource_metadata_handlers(*resources):
    for index, model in enumerate(resources):
        signals.post_save.connect(
            synchronize_resource_metadata_on_save,
            sender=model,
            dispatch_uid="waldur_mastermind.marketplace."
            f"synchronize_resource_metadata_on_save_{index}_{model.__class__}",
        )

        signals.post_delete.connect(
            synchronize_resource_metadata_on_delete,
            sender=model,
            dispatch_uid="waldur_mastermind.marketplace."
            f"synchronize_resource_metadata_on_delete_{index}_{model.__class__}",
        )


def sync_limits(sender, instance: Resource, created=False, **kwargs):
    """Synchronize resource limits."""
    if not created and not instance.tracker.has_changed("limits"):
        return
    transaction.on_commit(lambda: usage_handlers.update_or_create_quotas(instance))


def resource_has_been_changed(sender, instance: Resource, created=False, **kwargs):
    """Log resource changes.

    A change to ``attributes`` that only records who set ``paused`` or
    ``downscaled`` (``_policy_attribution``, written with the flag by staff and
    by policies) is not logged: the flag's own change says it, and logging the
    whole dict would put everything else in ``attributes`` -- credentials of
    some plugins -- in the event and the email to the project's members.
    """
    if created:
        return

    changed_fields = instance.tracker.changed().copy()
    for field in resources_models.Resource.NON_LOGGABLE_FIELDS:
        changed_fields.pop(field, None)
    if "attributes" in changed_fields and flag_attribution.without_entries(
        changed_fields["attributes"]
    ) == flag_attribution.without_entries(instance.attributes):
        changed_fields.pop("attributes")

    if not changed_fields:
        return

    changed = []

    def get_relative_object_name(field_name, value):
        if not value:
            return ""

        try:
            return str(
                getattr(resources_models.Resource, field_name.replace("_id", ""))
                .get_queryset()
                .get(id=value)
            )
        except ObjectDoesNotExist:
            return ""

    for field, old_value in sorted(changed_fields.items()):
        if field in ["last_sync"]:
            continue

        if field == "state":
            old_value_display = resources_models.Resource(
                state=old_value
            ).get_state_display()
            new_value_display = instance.get_state_display()
            # Skip if display values are equal
            if old_value_display == new_value_display:
                continue
            old_value = old_value_display
            new_value = new_value_display
        elif field == "project_id":
            old_value_display = get_relative_object_name("project_id", old_value)
            new_value_display = get_relative_object_name(
                "project_id", getattr(instance, field)
            )
            if old_value_display == new_value_display:
                continue
            old_value = old_value_display
            new_value = new_value_display
        elif field == "offering_id":
            old_value_display = get_relative_object_name("offering_id", old_value)
            new_value_display = get_relative_object_name(
                "offering_id", getattr(instance, field)
            )
            if old_value_display == new_value_display:
                continue
            old_value = old_value_display
            new_value = new_value_display
        else:
            new_value = getattr(instance, field)
            if field == "attributes":
                # Who set a flag may come with a policy's limit, which not
                # everyone who reads this event or email may see.
                old_value = flag_attribution.without_entries(old_value)
                new_value = flag_attribution.without_entries(new_value)
            # More robust comparison to handle date fields and other types
            if str(old_value) == str(new_value):
                continue

        if not old_value and not new_value:
            continue
        changed.append({"name": field, "from": old_value, "to": new_value})

    if not changed:
        return

    resource = instance

    template = (
        "Marketplace resource '{{ resource_name }}' has been changed. "
        "{% for field in changed %}"
        "{% if forloop.first %}Field{% else %}field{% endif %} "
        "'{{ field.name }}': from {{ field.from|safe }} to {{ field.to|safe }}"
        "{% if forloop.last %}.{% else %}, {% endif %}"
        "{% endfor %}"
    )

    context = {
        "resource_name": resource.name,
        "changed": changed,
    }

    event_logger.emit(
        event_logger.literal(Template(template).render(Context(context))),
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED,
        event_context={
            "resource": resource,
        },
        scopes=resources_log.get_resource_scopes(resource),
    )

    if not ResourceNotificationSettings.load().disable_sending_notifications_about_resource_update:
        transaction.on_commit(
            lambda: resources_tasks.notify_about_resource_change.delay(
                EventType.MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED, context, resource.uuid
            )
        )


def resource_state_has_been_changed(
    sender, instance: Resource, created=False, **kwargs
):
    """Handle resource state changes."""
    if created:
        return

    resource = instance

    if not resource.tracker.has_changed("state"):
        return

    if (
        resource.state == ResourceStates.OK
        and resource.tracker.previous("state") == ResourceStates.ERRED
        and resource.error_traceback
    ):
        resource.error_traceback = ""
        resource.save()


def delete_expired_project_if_every_resource_has_been_terminated(
    sender, instance: Resource, created=False, **kwargs
):
    """Schedule deletion of an expired project once its last resource is terminated."""
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state != ResourceStates.TERMINATED:
        return

    project = instance.project
    if not project.is_expired:
        return

    has_active_resources = (
        resources_models.Resource.objects.filter(project=project)
        .exclude(
            state__in=(
                ResourceStates.ERRED,
                ResourceStates.TERMINATED,
            )
        )
        .exists()
    )
    if has_active_resources:
        return

    # Deletion cascades through quota ledgers and can take minutes; run it in a
    # task instead of the request that terminated the last resource.
    project_uuid = project.uuid.hex
    transaction.on_commit(
        lambda: resources_tasks.delete_expired_project.delay(project_uuid)
    )


def guard_terminated_resource_role_change(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """Role change guard: nobody joins the team of a terminated resource, or
    of a resource project of one, nor has a role there changed. Revoking stays
    possible, to clear the team out."""
    if change == RoleChange.REVOKE:
        return
    if isinstance(scope, Resource):
        resource = scope
    elif isinstance(scope, resource_projects_models.ResourceProject):
        if scope.state == resource_projects_models.ResourceProject.States.TERMINATED:
            raise ValidationError(
                "Roles cannot be granted or changed in a terminated resource project."
            )
        resource = scope.resource
    else:
        return
    if resource.state == ResourceStates.TERMINATED:
        raise ValidationError(
            "Roles cannot be granted or changed in a terminated resource."
        )


def log_resource_limit_change_request_events(sender, instance, created=False, **kwargs):
    """Log events when resource limit change request is created or reviewed."""
    event_context = {
        "resource_limit_change_request": instance,
        "resource": instance.resource,
    }
    if created:
        transaction.on_commit(
            lambda: (
                resources_tasks.send_resource_limit_change_request_notification.delay(
                    instance.uuid.hex
                )
            )
        )
        event_logger.emit(
            "Resource limit change request has been created.",
            event_type=EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_CREATED,
            event_context=event_context,
            scopes=[instance.resource],
        )
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state == ReviewStates.APPROVED:
        transaction.on_commit(
            lambda: (
                resources_tasks.send_resource_limit_change_request_approved_notification.delay(
                    instance.uuid.hex
                )
            )
        )
        event_logger.emit(
            "Resource limit change request has been approved.",
            event_type=EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_APPROVED,
            event_context=event_context,
            scopes=[instance.resource],
        )
    elif instance.state == ReviewStates.REJECTED:
        transaction.on_commit(
            lambda: (
                resources_tasks.send_resource_limit_change_request_rejected_notification.delay(
                    instance.uuid.hex
                )
            )
        )
        event_logger.emit(
            "Resource limit change request has been rejected.",
            event_type=EventType.MARKETPLACE_RESOURCE_LIMIT_CHANGE_REQUEST_REJECTED,
            event_context=event_context,
            scopes=[instance.resource],
        )


def log_resource_end_date_change_request_events(
    sender, instance, created=False, **kwargs
):
    """Record who asked for an end date and what was decided.

    Unlike a limit change request, approving this one produces no order, so
    without these events the resource's audit trail would show the date moving
    with nothing explaining who asked for it — and a rejected request would
    leave no trace at all.
    """
    resource = instance.resource
    event_context = {
        "resource_end_date_change_request": instance,
        "resource": resource,
    }
    if created:
        event_logger.emit(
            f"{event_logger.literal(instance.created_by)} requested the end date of "
            f"resource {event_logger.literal(resource.name)} be changed to "
            f"{event_logger.literal(instance.requested_end_date)}.",
            event_type=EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CREATED,
            event_context=event_context,
            scopes=[resource],
        )
        return

    if not instance.tracker.has_changed("state"):
        return

    if instance.state == ReviewStates.APPROVED:
        event_logger.emit(
            f"{event_logger.literal(instance.reviewed_by)} approved changing the end "
            f"date of resource {event_logger.literal(resource.name)} to "
            f"{event_logger.literal(instance.requested_end_date)}.",
            event_type=EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_APPROVED,
            event_context=event_context,
            scopes=[resource],
        )
    elif instance.state == ReviewStates.REJECTED:
        event_logger.emit(
            f"{event_logger.literal(instance.reviewed_by)} rejected changing the end "
            f"date of resource {event_logger.literal(resource.name)} to "
            f"{event_logger.literal(instance.requested_end_date)}.",
            event_type=EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_REJECTED,
            event_context=event_context,
            scopes=[resource],
        )
    elif instance.state == ReviewStates.CANCELED:
        # Withdrawn by the requester, so there is no reviewer to name.
        event_logger.emit(
            f"{event_logger.literal(instance.created_by)} withdrew the request to "
            f"change the end date of resource {event_logger.literal(resource.name)} "
            f"to {event_logger.literal(instance.requested_end_date)}.",
            event_type=EventType.MARKETPLACE_RESOURCE_END_DATE_CHANGE_REQUEST_CANCELED,
            event_context=event_context,
            scopes=[resource],
        )


def notify_about_resource_end_date_change_request(
    sender, instance, created=False, **kwargs
):
    """Email approvers about a new request, and the requester about the verdict.

    The events above only reach people through generic event subscriptions,
    which send the bare event message with no context or link to act on.
    """
    if get_skip_side_effects():
        return

    if created:
        task = resources_tasks.send_resource_end_date_change_request_notification
    elif not instance.tracker.has_changed("state"):
        return
    elif instance.state == ReviewStates.APPROVED:
        task = (
            resources_tasks.send_resource_end_date_change_request_approved_notification
        )
    elif instance.state == ReviewStates.REJECTED:
        task = (
            resources_tasks.send_resource_end_date_change_request_rejected_notification
        )
    else:
        return

    request_uuid = instance.uuid.hex
    transaction.on_commit(lambda: task.delay(request_uuid))


def follow_grace_windows_when_offering_grace_changes(
    event: catalog_events.OfferingPluginOptionsChanged,
):
    """Subscribed on commit to ``catalog.events.OfferingPluginOptionsChanged``:
    apply a changed offering grace length now, not on the next daily run.

    Only a change to the length the offering resolves counts, so editing any
    other plugin option sends nothing.
    """
    offering = event.offering
    previous = Offering.grace_period_days_from(event.previous_plugin_options)
    if previous == offering.configured_grace_period_days():
        return
    resources_tasks.follow_offering_grace_windows.delay(offering.pk)


def update_resource_scope_availability_on_offering_state_change(
    event: catalog_events.OfferingStateChanged,
):
    """Subscribed on commit to ``catalog.events.OfferingStateChanged``: the
    resources' backend scopes cannot be managed while the offering is
    unavailable, and can be again once it leaves that state."""
    offering = event.offering

    if offering.state == OfferingStates.UNAVAILABLE:
        can_be_managed = False
    elif event.previous_state == OfferingStates.UNAVAILABLE:
        can_be_managed = True
    else:
        return

    resources_tasks.update_resource_scope_availability.delay(
        offering.uuid.hex, can_be_managed
    )


def disable_empty_service_settings(offering):
    service_settings = getattr(offering, "scope", None)
    if not service_settings:
        return

    if not isinstance(service_settings, structure_models.ServiceSettings):
        return

    if (
        not resources_models.Resource.objects.filter(offering=offering)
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
        resources_models.Resource.objects.filter(offering=offering)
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

    offering: catalog_models.Offering = instance.offering

    if offering.state != OfferingStates.ARCHIVED:
        return

    disable_empty_service_settings(offering)


def disable_service_settings_without_existing_resource_when_archived(
    event: catalog_events.OfferingStateChanged,
):
    """Subscribed in the transaction to ``catalog.events.OfferingStateChanged``:
    disable service settings without existing resources when an offering is
    archived."""
    if event.offering.state != OfferingStates.ARCHIVED:
        return

    disable_empty_service_settings(event.offering)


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
    event: catalog_events.OfferingStateChanged,
):
    """Subscribed in the transaction to ``catalog.events.OfferingStateChanged``:
    enable service settings with resources when an offering leaves the
    archive or changes state outside it."""
    if event.offering.state == OfferingStates.ARCHIVED:
        return

    enable_nonempty_service_settings(event.offering)


def fill_missing_resource_options(
    event: catalog_events.OfferingResourceOptionsChanged,
):
    """Subscribed in the transaction to
    ``catalog.events.OfferingResourceOptionsChanged``.

    Gives each live resource of the offering the values of its resource
    options it lacks; values already set are kept, so the options and the
    values they imply are written together or not at all.
    """
    offering = event.offering
    values_for = option_types.resource_backfill(offering)
    if values_for is None:
        return
    resources = (
        Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .only("id", "options", "attributes")
    )
    with transaction.atomic():
        for resource in resources.iterator():
            current = resource.options or {}
            missing = {
                name: value
                for name, value in values_for(resource.attributes).items()
                if name not in current
            }
            if missing:
                resource.options = {**current, **missing}
                resource.save(update_fields=["options"])
