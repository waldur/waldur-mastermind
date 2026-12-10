import datetime
import logging
import re
from collections import defaultdict
from decimal import Decimal
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers, status
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response

from waldur_core.core import events as domain_events
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.logging import event_logger
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.permissions import utils as permission_utils
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    get_permissions,
    has_user,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
)
from waldur_mastermind.common import mixins as common_mixins
from waldur_mastermind.common.utils import acting_as
from waldur_mastermind.marketplace import hooks, managers
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.limits import (
    add_limit_values,
    apply_derived_limits,
    derived_limit_inputs,
    increase_only_components,
    validate_limit_increase_only,
)
from waldur_mastermind.marketplace.catalog.options import derived_limits
from waldur_mastermind.marketplace.catalog.utils import validate_backend_id_format
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
    UsageLimitAction,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resource_projects import (
    models as resource_projects_models,
)
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import filters as resources_filters
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.utils import parse_date

logger = logging.getLogger(__name__)


def import_resource_metadata(resource: resources_models.Resource):
    instance = resource.scope
    fields = {"action", "action_details", "state", "runtime_state"}

    for field in fields:
        if field == "state":
            value = instance.get_state_display()
        else:
            value = getattr(instance, field, None)
        if field in fields:
            resource.backend_metadata[field] = value

    if instance.backend_id:
        resource.backend_id = instance.backend_id
    resource.name = instance.name
    resource.save(
        update_fields=["backend_metadata", "attributes", "name", "backend_id"]
    )


def renewal_limits(resource, new_limits):
    """The limits a renewal applies, validated and with derived limits set.

    Limits left out of the request keep their current values. The renewal is
    priced at these, the same limits the order's validation stores on it, so a
    derived limit sent by the client is never what is charged.
    """
    limits = {**(resource.limits or {}), **(new_limits or {})}
    # Validated even when no limits are sent: the order re-derives them, and a
    # stored derived limit can be stale (an option added after the resource).
    return validate_limits(limits, resource.offering, resource, plan=resource.plan)


def serialize_renewal_lines(lines):
    """``Resource.get_renewal_lines`` as JSON for a renewal order's attributes."""
    return [
        {
            "component_type": line["component_type"],
            "term": line["term"],
            "start": line["start"].isoformat(),
            "end": line["end"].isoformat(),
            # The days left of the current term; the extension, a whole number
            # of months, has none.
            "days": line.get("days"),
            "months_exact": str(
                Decimal(line["months_exact"]).quantize(
                    Decimal(1).scaleb(-common_mixins.PRICE_DECIMAL_PLACES)
                )
            )
            if line.get("months_exact") is not None
            else None,
            "current_limit": str(line["current_limit"]),
            "new_limit": str(line["new_limit"]),
            "quantity": str(line["quantity"]),
            "unit_price": str(line["unit_price"]),
            "total": str(line["total"]),
            "discount_percent": str(line["discount_percent"]),
            "discount_total": str(line["discount_total"]),
            "discount_deferred": line["discount_deferred"],
        }
        for line in lines
    ]


def validate_requested_limit_increase_only(resource, limits):
    """``validate_limit_increase_only`` for limits that have not been through
    ``validate_limits`` yet, such as a limit change request's: checked on the
    limits the server would derive from them, as an order would be."""
    limits = apply_derived_limits(
        limits or {},
        resource.offering,
        derived_limit_inputs(resource),
        plan=resource.plan,
        fallback=resource.limits,
    )
    validate_limit_increase_only(resource, limits)


def lock_and_validate_unique_options_of_resource(resource):
    """Reject bringing back a resource whose unique values are taken now.

    A terminated resource frees its values, so by the time it is restored
    another resource may hold them. Must run inside a transaction that also
    makes the resource live again, so the lock covers that write.
    """
    offering = resource.offering
    options = (offering.options or {}).get("options")
    resource_options = (offering.resource_options or {}).get("options")
    orders_unique_options.lock_offering_for_unique_options(
        offering, options, resource_options
    )
    orders_unique_options.validate_unique_options(
        offering,
        options,
        resource.attributes or {},
        "attributes",
        exclude_resource=resource,
    )
    orders_unique_options.validate_unique_options(
        offering,
        resource_options,
        resource.options or {},
        "options",
        exclude_resource=resource,
    )


def validate_unique_option_changes(resource, values):
    """Refuse ``values`` among the resource's options that another resource
    of the offering already holds.

    Only values that change are checked, as at provider approval: a client may
    send the whole option set, and a value the resource already holds, even
    one it shares with another resource from before the option was made
    unique, must not block the change.
    """
    current = resource.options or {}
    orders_unique_options.validate_unique_options(
        resource.offering,
        (resource.offering.resource_options or {}).get("options"),
        {key: value for key, value in values.items() if current.get(key) != value},
        "options",
        exclude_resource=resource,
    )


def lock_offering_for_option_changes(offering):
    """Take the offering's unique-options lock for a change of resource
    options. Must run inside the transaction that writes them."""
    orders_unique_options.lock_offering_for_unique_options(
        offering, (offering.resource_options or {}).get("options")
    )


def get_resource_state(state):
    mapping = {
        CoreStates.CREATION_SCHEDULED: ResourceStates.CREATING,
        CoreStates.CREATING: ResourceStates.CREATING,
        CoreStates.UPDATE_SCHEDULED: ResourceStates.UPDATING,
        CoreStates.UPDATING: ResourceStates.UPDATING,
        CoreStates.DELETION_SCHEDULED: ResourceStates.TERMINATING,
        CoreStates.DELETING: ResourceStates.TERMINATING,
        CoreStates.OK: ResourceStates.OK,
        CoreStates.ERRED: ResourceStates.ERRED,
    }
    return mapping.get(state, ResourceStates.ERRED)


def get_marketplace_offering_uuid(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).offering.uuid.hex
    except ObjectDoesNotExist:
        return


def get_marketplace_offering_plugin_options(serializer, scope) -> dict | None:
    try:
        return resources_models.Resource.objects.get(
            scope=scope
        ).offering.plugin_options
    except ObjectDoesNotExist:
        return


def get_marketplace_offering_name(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).offering.name
    except ObjectDoesNotExist:
        return


def get_marketplace_offering_type(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).offering.type
    except ObjectDoesNotExist:
        return


def get_marketplace_category_uuid(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(
            scope=scope
        ).offering.category.uuid.hex
    except ObjectDoesNotExist:
        return


def get_marketplace_category_name(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(
            scope=scope
        ).offering.category.title
    except ObjectDoesNotExist:
        return


def get_marketplace_resource_uuid(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).uuid.hex
    except ObjectDoesNotExist:
        return


def get_marketplace_plan_uuid(serializer, scope) -> str | None:
    try:
        resource = resources_models.Resource.objects.get(scope=scope)
        if resource.plan:
            return resource.plan.uuid.hex
    except ObjectDoesNotExist:
        return


def get_marketplace_resource_state(serializer, scope) -> str | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).get_state_display()
    except ObjectDoesNotExist:
        return


def get_is_usage_based(serializer, scope) -> bool | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).is_usage_based
    except ObjectDoesNotExist:
        return


def get_is_limit_based(serializer, scope) -> bool | None:
    try:
        return resources_models.Resource.objects.get(scope=scope).is_limit_based
    except ObjectDoesNotExist:
        return


def add_marketplace_offering(sender, fields, **kwargs):
    """Add marketplace offering related fields to the serializer."""
    fields["marketplace_offering_uuid"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_offering_uuid", get_marketplace_offering_uuid)

    fields["marketplace_offering_name"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_offering_name", get_marketplace_offering_name)

    fields["marketplace_offering_type"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_offering_type", get_marketplace_offering_type)

    fields["marketplace_offering_plugin_options"] = serializers.SerializerMethodField()
    setattr(
        sender,
        "get_marketplace_offering_plugin_options",
        get_marketplace_offering_plugin_options,
    )

    fields["marketplace_category_uuid"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_category_uuid", get_marketplace_category_uuid)

    fields["marketplace_category_name"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_category_name", get_marketplace_category_name)

    fields["marketplace_resource_uuid"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_resource_uuid", get_marketplace_resource_uuid)

    fields["marketplace_plan_uuid"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_plan_uuid", get_marketplace_plan_uuid)

    fields["marketplace_resource_state"] = serializers.SerializerMethodField()
    setattr(sender, "get_marketplace_resource_state", get_marketplace_resource_state)

    fields["is_usage_based"] = serializers.SerializerMethodField()
    setattr(sender, "get_is_usage_based", get_is_usage_based)

    fields["is_limit_based"] = serializers.SerializerMethodField()
    setattr(sender, "get_is_limit_based", get_is_limit_based)


class MoveResourceException(Exception):
    pass


@transaction.atomic
def move_resource(resource: resources_models.Resource, project):
    if project.customer.blocked:
        raise rf_exceptions.ValidationError("New customer must be not blocked")

    old_project = resource.project

    resource.project = project
    resource.save(update_fields=["project"])

    if resource.scope:
        resource.scope.project = project
        resource.scope.save(update_fields=["project"])

        for service_settings in structure_models.ServiceSettings.objects.filter(
            scope=resource.scope
        ):
            catalog_models.Offering.objects.filter(scope=service_settings).update(
                project=project
            )

    for order in resource.order_set.exclude(project=project):
        order.project = project
        order.save(update_fields=["project"])

    hooks.move_resource_invoice_items(resource, old_project, project)

    domain_events.publish(
        resource_events.ResourceMoved(resource=resource, old_project=old_project)
    )


def _force_approve_pending_terminate_order(pending_order):
    """Approve a stuck PENDING_CONSUMER terminate order as the system robot.

    Used by the scheduled end-date termination path so a resource past its
    end date is terminated even if the order's creator lacks APPROVE_ORDER.
    The order's `created_by` is left untouched — only who reviewed it changes.
    """
    orders_services.confirm_pending_terminate_order(
        pending_order, core_utils.get_system_robot()
    )


# Where TERMINATE_RESOURCE may be held for a resource: project manager/admin,
# customer owner, or the service provider. Shared by the terminate endpoint and
# the scheduled termination, which must pick an actor the endpoint accepts.
TERMINATE_RESOURCE_SOURCES = ["project", "project.customer", "offering.customer"]


class TerminationRefused(Exception):
    """``terminate_resource`` could not order the termination: why, as the
    terminate endpoint would have answered, with its HTTP status.

    ``rendered`` is the body the endpoint would have sent, as JSON; it is also
    the exception's message.
    """

    def __init__(self, detail, status_code: int):
        self.detail = detail
        self.status_code = status_code
        self.rendered = JSONRenderer().render(detail).decode()
        super().__init__(self.rendered)


def _ensure_may_order_termination(resource, user):
    """Refuse ``user`` as the terminate endpoint refuses who may not call it.

    Raises the endpoint's own exception: inactive, the resource not among those
    its consumer resource list shows them, or no permission to terminate it.
    """
    # Refused as the endpoint's token authentication refuses them.
    if not user.is_active:
        raise rf_exceptions.AuthenticationFailed(_("User inactive or deleted."))
    with acting_as(user) as request:
        # The terminate endpoint looks the resource up among those its consumer
        # resource list shows `user`; one it does not show them is not found,
        # so their termination is refused. TERMINATE_RESOURCE held on the
        # offering's organization alone does not show it.
        if not resources_filters.filter_resources_for_consumer(
            resources_models.Resource.objects.filter(pk=resource.pk), request
        ).exists():
            raise rf_exceptions.NotFound(_("No Resource matches the given query."))
        # The terminate endpoint's own permission check.
        if not permission_utils.has_permission_on_any_source(
            request,
            PermissionEnum.TERMINATE_RESOURCE,
            resource,
            TERMINATE_RESOURCE_SOURCES,
        ):
            raise rf_exceptions.PermissionDenied()


def may_order_termination(resource, user) -> bool:
    """Whether ``user`` passes the terminate endpoint's access checks for
    ``resource``; the order's own checks are not run."""
    try:
        _ensure_may_order_termination(resource, user)
    except rf_exceptions.APIException:
        return False
    return True


def terminate_resource(
    resource, user, termination_comment=None, scheduled=False, order_author=None
):
    """Place a termination order for the resource, as `user`; the order, or
    None when there is nothing to do.

    Ordered as the terminate endpoint orders it, with every check the endpoint
    runs for `user`: who may terminate the resource, its state, and the
    order's own checks, which see a request authenticated as `user`. A refusal
    raises `TerminationRefused`. `order_author` names somebody else as the
    person the order is for, leaving `user` as the identity the work is carried
    out under; see `resources.services.place_resource_order`.
    """
    # Imported here: resources.services imports this module.
    from waldur_mastermind.marketplace.resources import services as resources_services

    if scheduled:
        pending_order = orders_utils.get_pending_consumer_terminate_order(resource)
        if pending_order:
            _force_approve_pending_terminate_order(pending_order)
            return

    # Who may not terminate the resource is refused before anything changes:
    # cancelling the pending orders below commits on its own.
    try:
        _ensure_may_order_termination(resource, user)
    except rf_exceptions.APIException as exc:
        raise TerminationRefused(exc.detail, exc.status_code) from exc

    # Terminate pending orders if they exist
    for order in orders_models.Order.objects.filter(
        resource=resource,
        state__in=(
            [OrderStates.PENDING_CONSUMER]
            if scheduled
            else [
                OrderStates.PENDING_CONSUMER,
                OrderStates.PENDING_PROVIDER,
            ]
        ),
    ):
        orders_services.cancel_order(
            order=order, actor=user, termination_comment=termination_comment
        )

    if orders_models.Order.objects.filter(
        resource=resource, state=OrderStates.EXECUTING
    ):
        logger.info(
            "Terminate order has not been created because other executing orders exist."
        )
        return

    # At most one attempt per local day. A rolling 24-hour window skipped every
    # other run of the daily sweep: the order fails a few minutes after the
    # sweep places it, so the next day's sweep found it 23-and-a-bit hours old.
    if orders_models.Order.objects.filter(
        resource=resource,
        state=OrderStates.ERRED,
        type=OrderTypes.TERMINATE,
        modified__gte=timezone.localtime().replace(
            hour=0, minute=0, second=0, microsecond=0
        ),
    ).exists():
        logger.info(
            "Skipping terminate for resource %s — ERRED terminate order exists today.",
            resource,
        )
        return

    try:
        with acting_as(user) as request:
            order = resources_services.request_termination(
                resource=resource,
                actor=orders_services.OrderActor.from_request(request),
                order_author=order_author,
            )
    except rf_exceptions.APIException as exc:
        raise TerminationRefused(exc.detail, exc.status_code) from exc

    if scheduled:
        # The freshly created order may still be PENDING_CONSUMER if `user`
        # couldn't get it approved themselves (e.g. no APPROVE_ORDER). Force
        # it through now rather than waiting for tomorrow's sweep to catch it
        # via the pending_order branch above.
        new_pending_order = orders_models.Order.objects.filter(
            pk=order.pk, state=OrderStates.PENDING_CONSUMER
        ).first()
        if new_pending_order:
            _force_approve_pending_terminate_order(new_pending_order)

    return order


def get_creation_order_author(resource):
    """The person the resource's own creation order was placed for, if it was
    placed on their behalf.

    An order placed by one of the automated sweeps is nobody's doing, so the
    only name it can carry is one decided earlier. A creation order placed
    automatically holds that decision: a call names the author of the orders
    it places when it grants a resource (`proposal.utils.resolve_order_author`),
    so carrying the name over keeps the termination ticket on the same desk as
    the creation one -- without this app having to know that calls exist.

    A creation order somebody placed themselves decided nothing of the kind.
    It says who ordered the resource, possibly years ago and possibly somebody
    who has left the project since, and naming them would route the ticket and
    the order mail to a person the project may no longer include. Those are
    left to the robot and the project-role fallback, as before.

    Returns None for a resource with no such creation order: one ordered by a
    person, an imported one, or one reconciled from a backend orphan.
    """
    creating_order = (
        orders_models.Order.objects.filter(
            resource=resource, type=OrderTypes.CREATE, placed_automatically=True
        )
        .select_related("created_by")
        .order_by("created")
        .first()
    )
    return creating_order.created_by if creating_order else None


def schedule_resources_termination(resources, termination_comment=None, user=None):
    if not resources:
        return

    system_robot = core_utils.get_system_robot()

    for resource in resources:
        # A separate variable per iteration is required: rebinding `user`
        # would short-circuit the fallback chain on the next iteration and
        # attribute every later resource to the first resource's actor.
        #
        # The termination is ordered as the candidate, with the terminate
        # endpoint's checks, so a candidate it would refuse is skipped: an
        # inactive user; one who can no longer terminate the resource --
        # removed from the project after requesting its end date, say; or a
        # provider owner who set or approved the end date, who holds
        # TERMINATE_RESOURCE through the offering's organization but does not
        # see the resource as a consumer. Ordered as any of them, the
        # termination would be refused on every run and never placed.
        candidates = [
            candidate
            for candidate in dict.fromkeys(
                (
                    user,
                    resource.end_date_requested_by,
                    resource.project.end_date_requested_by,
                )
            )
            if candidate is not None and may_order_termination(resource, candidate)
        ]

        for actor in candidates:
            # Somebody asked for this termination, so the request is made as
            # them and the order is theirs, as it has always been -- including
            # being announced to the offering's notification recipients. One
            # who cannot approve it themselves is still force-approved by
            # terminate_resource.
            try:
                terminate_resource(resource, actor, termination_comment, scheduled=True)
                break
            except TerminationRefused as exc:
                # Refused by the order's own checks. Any refusal moves on to
                # the next requester and then the robot, on purpose: one about
                # the person, such as Terms of Service consent, would repeat
                # on every run. One about the resource or its organization --
                # a blocked customer, a state it cannot be terminated from --
                # refuses the robot too, which then logs it as an error.
                logger.warning(
                    "Terminating resource %s as %s, who requested its end "
                    "date, was refused with HTTP %s (%s); trying the next "
                    "requester, or the automatic termination.",
                    resource.uuid.hex,
                    actor,
                    exc.status_code,
                    exc.rendered,
                )
        else:
            _schedule_automatic_termination(resource, system_robot, termination_comment)


def _schedule_automatic_termination(resource, system_robot, termination_comment):
    """Order the termination nobody who asked for it could order, as the robot."""
    # Nobody asked, or nobody who asked can order it. A creation order
    # placed on somebody's behalf carries the name its orders are for --
    # for a granted resource, the contact the call named -- and naming them
    # is what keeps the helpdesk ticket off whoever happens to hold the
    # first project role. They hold no role on the project in the general
    # case, so the request is made as the robot and the order is marked
    # placed_automatically, which keeps provisioning with the robot from
    # there on. An inactive one can no longer be reached, and a resource
    # somebody ordered themselves names nobody: both leave an ordinary
    # robot-placed order, as before.
    author = get_creation_order_author(resource)
    if author is None or not author.is_active:
        author = system_robot
    order_author = None if author == system_robot else author

    try:
        terminate_resource(
            resource,
            system_robot,
            termination_comment,
            scheduled=True,
            order_author=order_author,
        )
    except TerminationRefused as exc:
        # Include the HTTP status and resource state so a repeating failure
        # is diagnosable from the log alone: retrying the daily sweep will
        # keep failing identically until whatever refused it changes.
        logger.error(
            "Terminating resource %s (state=%s, offering=%s, project=%s, "
            "author=%s) has failed with HTTP %s. %s",
            resource.uuid.hex,
            resource.get_state_display(),
            resource.offering,
            resource.project,
            author,
            exc.status_code,
            exc.rendered,
        )


def get_plan_period(resource, date):
    return (
        resources_models.ResourcePlanPeriod.objects.filter(
            Q(start__lte=date) | Q(start__isnull=True)
        )
        .filter(Q(end__gt=date) | Q(end__isnull=True))
        .filter(resource=resource)
        .order_by("start")
        .last()
    )


def get_plan_period_for_billing(resource: resources_models.Resource, date):
    """Resolve the plan period a usage recorded for the billing month of ``date``
    should be attached to.

    Site agents report usage dated to the first of the billing month. A resource
    that became active mid-month has a :class:`ResourcePlanPeriod` starting after
    that date, so the point-in-time :func:`get_plan_period` lookup misses it and
    the usage would be stored with ``plan_period=None`` (suppressing billing).

    Resolution order:

    1. Exact point-in-time match at ``date`` (unchanged behaviour).
    2. Any plan period overlapping the billing month ``[month_start, month_end]``
       — this catches mid-month resources. The invoice item start is clamped to
       ``max(plan_period.start, month_start)`` downstream, so a mid-month
       resource is only charged from when it became active.
    3. If the resource is billable and active but has *no* plan period at all
       (e.g. it reached OK without a ``CREATING -> OK`` transition) and this is
       the current billing month, create one so current usage can be billed.
       Historical (past-month) backfills are intentionally left unresolved.
    """
    plan_period = get_plan_period(resource, date)
    if plan_period is not None:
        return plan_period

    month_start = core_utils.month_start(date)
    month_end = core_utils.month_end(date)
    plan_period = (
        resources_models.ResourcePlanPeriod.objects.filter(resource=resource)
        .filter(Q(start__lte=month_end) | Q(start__isnull=True))
        .filter(Q(end__gte=month_start) | Q(end__isnull=True))
        .order_by("start")
        .last()
    )
    if plan_period is not None:
        return plan_period

    if (
        resource.plan
        and resource.state in [ResourceStates.OK, ResourceStates.UPDATING]
        and month_start == core_utils.month_start(timezone.now())
        and not resources_models.ResourcePlanPeriod.objects.filter(
            resource=resource
        ).exists()
    ):
        logger.info(
            "Creating missing Resource Plan Period for resource %s (UUID: %s)",
            resource.name,
            resource.uuid.hex,
        )
        plan_period = resources_models.ResourcePlanPeriod.objects.create(
            resource=resource,
            plan=resource.plan,
            start=resource.created,
            end=None,
        )

    return plan_period


def get_or_create_plan_period(resource: resources_models.Resource, date):
    plan_period = get_plan_period(resource, date)

    if (
        plan_period is None
        and resource.plan
        and resource.state in [ResourceStates.OK, ResourceStates.UPDATING]
    ):
        logger.info(
            "Creating missing Resource Plan Period for resource %s (UUID: %s)",
            resource.name,
            resource.uuid.hex,
        )
        plan_period = resources_models.ResourcePlanPeriod.objects.create(
            resource=resource,
            plan=resource.plan,
            start=resource.created,
            end=None,
        )

    return plan_period


def get_or_create_plan_period_for_historical_backfill(
    resource: resources_models.Resource, date
):
    """Resolve or create the plan period for a historical billing month.

    Mirrors ``get_plan_period_for_billing``'s overlap resolution, but —
    unlike that function — will also create a missing
    :class:`ResourcePlanPeriod` for a PAST billing month, not just the
    current one.

    This is intentionally a separate function, not a relaxed version of
    ``get_plan_period_for_billing``: ordinary live usage-reporting API calls
    must keep refusing to retroactively fabricate billing history for a past
    month. Only an explicit, staff-triggered backfill
    (the ``rebill_historical_usage`` management command) should ever call
    this.
    """
    plan_period = get_plan_period(resource, date)
    if plan_period is not None:
        return plan_period

    month_start = core_utils.month_start(date)
    month_end = core_utils.month_end(date)
    plan_period = (
        resources_models.ResourcePlanPeriod.objects.filter(resource=resource)
        .filter(Q(start__lte=month_end) | Q(start__isnull=True))
        .filter(Q(end__gte=month_start) | Q(end__isnull=True))
        .order_by("start")
        .last()
    )
    if plan_period is not None:
        return plan_period

    if resource.plan and resource.state in [
        ResourceStates.OK,
        ResourceStates.UPDATING,
    ]:
        # Bound the fabricated period so it can never overlap an existing
        # one: cap its end at the next later period's start (if any), and
        # its start at the previous earlier period's end (if any). Without
        # this, an open-ended (`end=None`) period created here for a gap
        # that has OTHER periods on either side would overlap them,
        # corrupting get_plan_period's point-in-time resolution for dates
        # outside this historical month too.
        following_start = (
            resources_models.ResourcePlanPeriod.objects.filter(
                resource=resource, start__gte=month_end
            )
            .order_by("start")
            .values_list("start", flat=True)
            .first()
        )
        preceding_end = (
            resources_models.ResourcePlanPeriod.objects.filter(
                resource=resource, end__lte=month_start
            )
            .order_by("-end")
            .values_list("end", flat=True)
            .first()
        )
        start = (
            max(resource.created, preceding_end) if preceding_end else resource.created
        )
        logger.warning(
            "Creating missing historical Resource Plan Period for resource %s "
            "(UUID: %s) covering %s using its CURRENT plan (%s) -- the plan "
            "actually active during that historical month could not be "
            "determined from existing ResourcePlanPeriod records and may "
            "differ.",
            resource.name,
            resource.uuid.hex,
            month_start,
            resource.plan,
        )
        plan_period = resources_models.ResourcePlanPeriod.objects.create(
            resource=resource,
            plan=resource.plan,
            start=start,
            end=following_start,
        )

    return plan_period


def is_held_by_project_grace(resource, today=None) -> bool:
    """Whether an end date keeps ``resource`` paused.

    On offerings that support pausing, a resource is held paused from the
    start of its grace window until it is terminated:

    - inside the grace window its offering resolves;
    - once that window's effective end has passed, while termination is
      retried;
    - from the raw end date when the offering sets no grace (unset on a
      resource's own end date, or 0 / ``disable_grace_period`` on the project
      end date).

    The hold covers the time a termination takes, including failed attempts
    and their retries: without it, a resource whose termination failed is
    back in OK and open to new work, such as SLURM jobs that keep the account
    from ever being removed. Every mechanism that lifts a pause automatically
    must leave such a resource paused, whoever set the flag first.
    """
    if not (resource.offering.plugin_options or {}).get("supports_pausing"):
        return False
    today = today or timezone.localdate()
    if resource.is_in_grace_period_on(today):
        return True
    resource_end = resource.resource_effective_end()
    if resource_end and resource_end <= today:
        return True
    project_end = resource.project_effective_end()
    return bool(project_end and project_end <= today)


def _pause_held_resource(resource, reason) -> bool:
    """Pause ``resource`` and mark the pause as the end-date hold's own.

    ``reason`` completes "has been paused because ..." and may name the project
    as ``{project_name}``.
    """
    if resource.paused:
        return False
    resource.paused = True
    resource.paused_by_grace_period = True
    resource.save(update_fields=["paused", "paused_by_grace_period"])
    logger.info(
        "Resource %s paused because %s",
        resource.uuid,
        reason.format(project_name=resource.project.uuid),
    )
    event_logger.emit(
        f"Resource {{resource_name}} has been paused because {reason}.",
        event_type=EventType.MARKETPLACE_RESOURCE_PAUSED,
        event_context={"resource": resource, "project": resource.project},
        scopes=[resource, resource.project, resource.project.customer],
    )
    return True


def pause_for_project_grace(resource) -> bool:
    """Pause ``resource`` because its project is in the grace period.

    Marks the pause as the grace period's own (``paused_by_grace_period``) so it
    can be lifted when the project leaves the grace period. A resource that is
    already paused is left alone and not claimed: that pause belongs to whoever
    set it. Returns True if the resource was paused.
    """
    return _pause_held_resource(
        resource, "project {project_name} has entered the grace period"
    )


def pause_for_resource_grace(resource) -> bool:
    """Pause ``resource`` because its own end date has entered the grace window."""
    return _pause_held_resource(resource, "it has entered the grace period")


def pause_for_grace(resource, today=None) -> bool:
    """Pause ``resource`` for whichever clock has it in the grace window.

    A resource clock on its own names the resource. A project clock, including
    when both are open, names the project, which is the message the project
    path has always used. ``today`` is the caller's date, so a daily task does
    not read the clock again.
    """
    today = today or timezone.localdate()
    project = resource.project
    project_open = bool(
        project
        and project.end_date
        and resource.project_grace_days() > 0
        and project.end_date < today
    )
    if not project_open and resource.end_date:
        return pause_for_resource_grace(resource)
    return pause_for_project_grace(resource)


def pause_for_project_end_date(resource) -> bool:
    """Pause ``resource`` before it is terminated for its project's end date.

    The pause stops new work while the termination runs and stays through
    failed attempts (see ``is_held_by_project_grace``). It is marked like a
    grace-period pause, so it is lifted the same way if the end date is
    extended. Returns True if the resource was paused.
    """
    return _pause_held_resource(
        resource, "project {project_name} has reached its end date"
    )


def pause_for_resource_end_date(resource) -> bool:
    """Pause ``resource`` before it is terminated for its own end date.

    Like ``pause_for_project_end_date``: held until the termination succeeds,
    lifted if the end date is extended. Returns True if the resource was paused.
    """
    return _pause_held_resource(resource, "it has reached its end date")


def pause_for_end_date_hold(resource, today=None) -> bool:
    """Pause a resource ``is_held_by_project_grace`` holds, naming the right reason."""
    today = today or timezone.localdate()
    resource_end = resource.resource_effective_end()
    if resource_end and resource_end <= today:
        return pause_for_resource_end_date(resource)
    if resource.is_in_grace_period_on(today):
        return pause_for_grace(resource, today)
    return pause_for_project_end_date(resource)


GRACE_SIGNAL_EVENT_TYPES = (
    EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED,
    EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED,
    EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED,
)


def _grace_signal_feed():
    return logging_models.Feed.objects.filter(
        content_type=ContentType.objects.get_for_model(resources_models.Resource),
        event__event_type__in=GRACE_SIGNAL_EVENT_TYPES,
    )


def _latest_grace_signal(resource) -> str | None:
    return (
        _grace_signal_feed()
        .filter(object_id=resource.pk)
        .order_by("-event__created")
        .values_list("event__event_type", flat=True)
        .first()
    )


def resources_with_open_grace_signal() -> set[int]:
    """Ids of resources whose latest grace signal is "started".

    A daily task reads this once, so a resource outside its window is only
    looked at again while a provider still holds an open signal for it.
    """
    latest = (
        _grace_signal_feed()
        .filter(object_id=OuterRef("object_id"))
        # Events recorded in the same instant keep the order they were
        # recorded in.
        .order_by("-event__created", "-event__id")
        .values("event__event_type")[:1]
    )
    return set(
        _grace_signal_feed()
        .filter(event__event_type=EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED)
        .annotate(latest=Subquery(latest))
        .filter(latest=EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED)
        .values_list("object_id", flat=True)
    )


def _grace_signal_scopes(resource):
    """Consumer scopes, plus the offering and its provider so the provider's
    audit log shows the window opening and closing."""
    provider = resource.offering.customer
    scopes = [
        resource,
        resource.project,
        resource.project.customer,
        resource.offering,
        provider,
    ]
    unique = []
    seen = set()
    for scope in scopes:
        if scope is None:
            continue
        key = (scope._meta.label, scope.pk)
        if key in seen:
            continue
        seen.add(key)
        unique.append(scope)
    return unique


def _emit_grace_signal(resource, event_type) -> None:
    event_logger.emit(
        {
            EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED: (
                "Resource {resource_name} has entered its grace period."
            ),
            EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED: (
                "The grace period of resource {resource_name} has ended."
            ),
            EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED: (
                "The grace period of resource {resource_name} has been cancelled "
                "because its end date was moved."
            ),
        }[event_type],
        event_type=event_type,
        event_context={"resource": resource},
        scopes=_grace_signal_scopes(resource),
    )
    domain_events.publish(
        resource_events.ResourceGracePeriodChanged(
            resource=resource, event_type=event_type
        )
    )


def sync_grace_period_signal(resource, today=None) -> bool:
    """Emit started, ended or cancelled once per window. True when it emitted.

    The API flag is computed, so it is current without this. The event is the
    edge: started when the resource is in the window and the previous signal is
    not "started". Leaving the window after "started" is ended when the
    effective end date has passed, and cancelled when an end date was moved
    past today or cleared. A repeated daily run does not emit again.

    Each emit publishes ``ResourceGracePeriodChanged``, on which the site
    agent module pushes the resource to the offering's agent.
    """
    if get_skip_side_effects() or resource.pk is None:
        return False
    # A resource that is not running has nothing for a provider to act on.
    # Termination closes the window through end_grace_period_signal first.
    if resource.state not in (ResourceStates.OK, ResourceStates.ERRED):
        return False
    today = today or timezone.localdate()
    in_grace = resource.is_in_grace_period_on(today)
    latest = _latest_grace_signal(resource)
    started = EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED
    if in_grace and latest != started:
        event_type = started
    elif not in_grace and latest == started:
        effective = resource.effective_end_date
        if effective and effective < today:
            event_type = EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED
        else:
            event_type = EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_CANCELLED
    else:
        return False
    _emit_grace_signal(resource, event_type)
    return True


def end_grace_period_signal(resource) -> bool:
    """Emit ended for a resource about to be terminated with an open window.

    On the last day of the window the resource is still in it and is
    terminated the same day, after which ``sync_grace_period_signal`` no longer
    looks at it. True when it emitted.
    """
    if get_skip_side_effects() or resource.pk is None:
        return False
    if _latest_grace_signal(resource) != (
        EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_STARTED
    ):
        return False
    _emit_grace_signal(resource, EventType.MARKETPLACE_RESOURCE_GRACE_PERIOD_ENDED)
    return True


# Events after which a pause can no longer be attributed to the grace period: a
# policy paused or unpaused the resource, or its paused flag was changed by
# anything else (staff, per-resource policy evaluation) -- such saves are logged
# as a resource update naming the field.
_LATER_PAUSE_CHANGE = Q(
    event__event_type__in=(
        EventType.RESET_PAUSING,
        EventType.REQUEST_PAUSING,
        EventType.REQUEST_SLURM_RESOURCE_PAUSING,
    )
) | Q(
    event__event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_SUCCEEDED,
    # "Field 'paused'" when it is the first changed field, "field 'paused'" after
    event__message__icontains="field 'paused'",
)


def adopt_grace_period_pauses() -> int:
    """Mark grace-period pauses that do not carry ``paused_by_grace_period``.

    A resource still paused whose last pause-related change is the grace-period
    pause event (only the end-date hold's pause helpers emit it) was paused by the
    grace period, even if the marker is missing -- pauses from before the marker
    existed, or a marker lost on the way. Marking them lets
    ``release_project_grace_pauses`` lift them once their project leaves the
    grace period, including projects whose end date was already extended.
    Returns the number of resources marked.
    """
    feed = logging_models.Feed.objects.filter(
        content_type=ContentType.objects.get_for_model(resources_models.Resource),
        object_id=OuterRef("pk"),
    )
    last_grace_pause = (
        feed.filter(event__event_type=EventType.MARKETPLACE_RESOURCE_PAUSED)
        .order_by("-event__created")
        .values("event__created")[:1]
    )
    unmarked = (
        resources_models.Resource.objects.filter(
            paused=True,
            paused_by_grace_period=False,
            offering__plugin_options__supports_pausing=True,
        )
        .exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))
        .exclude(usage_limit_restriction=UsageLimitAction.FLAG[UsageLimitAction.PAUSE])
        .annotate(last_grace_pause=Subquery(last_grace_pause))
        .filter(last_grace_pause__isnull=False)
    )
    later_change = feed.filter(
        _LATER_PAUSE_CHANGE, event__created__gt=OuterRef("last_grace_pause")
    )
    adopted = list(
        unmarked.annotate(changed_since=Exists(later_change))
        .filter(changed_since=False)
        .values_list("pk", flat=True)
    )
    if adopted:
        resources_models.Resource.objects.filter(pk__in=adopted).update(
            paused_by_grace_period=True
        )
        logger.info("Marked %s resources as paused by grace period", len(adopted))
    return len(adopted)


# Checks (resource -> bool) telling whether a mechanism that pauses resources
# on its own still wants a resource paused. Apps that pause resources register
# theirs in AppConfig.ready() -- the policy app does -- so marketplace does not
# depend on them.
PAUSE_KEEPERS = []


def another_reason_keeps_paused(resource) -> bool:
    """Whether a usage-limit restriction or a registered keeper still wants ``resource`` paused.

    Checked before an automatic mechanism lifts a pause it does not own alone:
    the grace-period release, and SLURM policies lifting pauses under their limit.
    """
    return resource.usage_limit_restriction == UsageLimitAction.FLAG[
        UsageLimitAction.PAUSE
    ] or any(keeper(resource) for keeper in PAUSE_KEEPERS)


# Checks (resource -> bool) telling whether a mechanism that downscales
# resources on its own still wants a resource downscaled. The downscale
# counterpart of PAUSE_KEEPERS, registered the same way.
DOWNSCALE_KEEPERS = []


def another_reason_keeps_downscaled(resource, exclude_policy=None) -> bool:
    """Whether a usage-limit restriction or a registered keeper still wants ``resource`` downscaled.

    Checked before an automatic mechanism lifts a downscale it does not own
    alone: SLURM policies lifting a downscale under their limit, and a SLURM
    action removed from its policy. ``exclude_policy`` is the policy asking,
    passed on so keepers need not weigh it again; keepers take it as a keyword.
    """
    return resource.usage_limit_restriction == UsageLimitAction.FLAG[
        UsageLimitAction.DOWNSCALE
    ] or any(
        keeper(resource, exclude_policy=exclude_policy) for keeper in DOWNSCALE_KEEPERS
    )


def release_project_grace_pauses(resources, today=None) -> list:
    """Lift the grace-period pause from resources whose project left the grace period.

    Only pauses the grace period set itself (``paused_by_grace_period``) are
    considered. A project that is now expired keeps its resources paused until
    they are terminated. The marker is always cleared, but ``paused`` stays set
    while another automatic reason still applies: a usage-limit restriction, or
    any registered keeper (``PAUSE_KEEPERS``: a firing cost policy,
    usage over a SLURM policy's grace limit). Returns the resources that were
    unpaused.
    """
    candidate_ids = list(
        resources.filter(paused_by_grace_period=True)
        .exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))
        .values_list("pk", flat=True)
    )
    if not candidate_ids:
        return []

    today = today or timezone.localdate()
    unpaused = []
    with transaction.atomic():
        for resource in (
            resources_models.Resource.objects.filter(pk__in=candidate_ids)
            .select_related("offering", "project__customer")
            .select_for_update(of=("self",))
            .order_by("pk")
        ):
            if not resource.paused_by_grace_period:
                continue
            if is_held_by_project_grace(resource, today) or resource.project.is_expired:
                continue
            resource.paused_by_grace_period = False
            update_fields = ["paused_by_grace_period"]
            if resource.paused and not another_reason_keeps_paused(resource):
                resource.paused = False
                update_fields.append("paused")
                unpaused.append(resource)
            resource.save(update_fields=update_fields)

    for resource in unpaused:
        logger.info(
            "Resource %s unpaused: the end date of project %s or of the resource "
            "no longer holds it paused",
            resource.uuid,
            resource.project.uuid,
        )
        event_logger.emit(
            "Resource {resource_name} has been unpaused because its end date, "
            "or that of project {project_name}, no longer holds it paused.",
            event_type=EventType.RESET_PAUSING,
            event_context={"resource": resource, "project": resource.project},
            scopes=[resource, resource.project, resource.project.customer],
        )
    return unpaused


def offering_allows_end_date_change_requests(offering: catalog_models.Offering) -> bool:
    """Whether this offering accepts end date change requests.

    When enabled, users who may not set the date themselves can ask for it, and
    whoever holds the permission — or an external approval system acting on
    their behalf — decides.

    Prepaid offerings are excluded whatever the option says: they extend through
    the renewal action, which enforces duration bounds and charges upfront, and
    an arbitrary-date path would bypass both.
    """
    if offering.components.filter(is_prepaid=True).exists():
        return False
    return bool(
        _displayed_plugin_options(offering).get(
            "enable_resource_end_date_change_requests"
        )
    )


def _displayed_plugin_options(offering: catalog_models.Offering) -> dict:
    """The plugin options the API shows for this offering.

    A child offering is rendered with its parent's plugin options (see
    ``ProviderOfferingDetailsSerializer.get_fields``), so a consumer-facing
    switch read from the child's own options would disagree with what the UI
    shows and would not be editable where the UI edits it.
    """
    source = offering.parent if offering.parent_id else offering
    return source.plugin_options or {}


def offering_allows_limit_change_requests(offering: catalog_models.Offering) -> bool:
    """Whether this offering accepts resource limit change requests.

    Off unless the offering opts in. When enabled, users who may not change the
    limits themselves can ask for new ones, and holders of the limits
    permission decide; approval submits an update order.
    """
    return bool(
        _displayed_plugin_options(offering).get("enable_resource_limit_change_requests")
    )


def validate_end_date_for_resource(resource: resources_models.Resource, end_date):
    """Validate a requested end date against the resource and its offering.

    Wraps validate_end_date with the arguments derived from the resource, so the
    request path and the approval path apply identical rules. Termination
    offsets are measured from the creation order's start date when provisioning
    was delayed, same as at order creation time.
    """
    if not end_date:
        raise serializers.ValidationError({"end_date": _("End date is required.")})

    creation_order = resource.creation_order
    return validate_end_date(
        offering=resource.offering,
        created_date=timezone.localdate(resource.created),
        end_date=end_date,
        start_date=creation_order.start_date if creation_order else None,
        project_end_date=resource.project.end_date if resource.project else None,
    )


class SafeFormatDict(dict):
    """A dict subclass that returns empty string for missing keys during str.format_map()."""

    def __missing__(self, key):
        return ""


def render_resource_name_pattern(
    pattern, project, offering, plan=None, attributes=None
):
    resource_count = resources_models.Resource.objects.filter(
        project=project, offering=offering
    ).count()
    context = SafeFormatDict(
        customer_name=project.customer.name,
        customer_slug=project.customer.slug,
        project_name=project.name,
        project_slug=project.slug,
        offering_name=offering.name,
        offering_slug=offering.slug,
        plan_name=plan.name if plan else "",
        counter=str(resource_count + 1) if resource_count else "",
        attributes=SafeFormatDict(attributes or {}),
    )
    result = pattern.format_map(context)
    result = result.lower()
    result = re.sub(r"[^A-Za-z0-9.-]", "-", result)
    return core_utils.remove_duplicate_hyphens(result).strip("-")


def generate_resource_name(
    project: structure_models.Project,
    offering: catalog_models.Offering,
    plan=None,
    attributes=None,
):
    pattern = (offering.plugin_options or {}).get("resource_name_pattern")
    if pattern:
        try:
            return render_resource_name_pattern(
                pattern, project, offering, plan=plan, attributes=attributes
            )
        except (KeyError, ValueError, IndexError):
            logger.warning(
                "Failed to render resource_name_pattern %r for offering %s, falling back to default.",
                pattern,
                offering.uuid,
            )

    resource_count = resources_models.Resource.objects.filter(
        project=project, offering=offering
    ).count()
    parts = [
        project.customer.slug,
        project.slug,
        offering.slug,
    ]
    result = "-".join(parts)
    result = result.lower()
    result = result.replace("_", "-")

    if resource_count:
        result += "-" + str(resource_count + 1)

    return core_utils.remove_duplicate_hyphens(result)


def _resource_termination_groups(project):
    """Active parent resources grouped by the date they actually terminate.

    Returns how many terminate on the project's own effective end, and one
    group per offering and date that resolves somewhere else. Child resources
    are left out: they are terminated with their parent. An empty group list
    means every resource follows the project date.
    """
    project_end = project.get_effective_end_date()
    today = timezone.localdate()
    on_project_date = 0
    counts = {}
    resources = (
        resources_models.Resource.objects.filter(
            project=project,
            offering__parent__isnull=True,
        )
        .exclude(state=ResourceStates.TERMINATED)
        .select_related("offering", "project", "project__customer")
    )
    for resource in resources:
        end = resource.effective_end_date
        if end == project_end:
            on_project_date += 1
            continue
        # Identity, not the name: two offerings can share a name.
        key = (resource.offering_id, end)
        name, count = counts.get(key, (resource.offering.name, 0))
        counts[key] = (name, count + 1)
    groups = [
        {
            "offering_name": name,
            "termination_date": end,
            "resource_count": count,
            "past_due": end is not None and end < today,
        }
        for (offering_id, end), (name, count) in sorted(
            counts.items(),
            key=lambda item: (
                item[0][1] or datetime.date.min,
                item[1][0],
                item[0][0],
            ),
        )
    ]
    return on_project_date, groups


def notification_about_project_ending(end_date):
    projects_by_recipient = defaultdict(list)

    # Find projects where the effective end date (including grace period) matches the target date
    candidate_projects = structure_models.Project.available_objects.exclude(
        end_date__isnull=True
    )
    expired_projects = []

    for project in candidate_projects:
        effective_end_date = project.get_effective_end_date()
        if effective_end_date == end_date:
            expired_projects.append(project)

    # If there are no expired projects, we don't need to send notifications
    if not expired_projects:
        logger.info("No projects found with effective_end_date=%s", end_date)
        return

    for project in expired_projects:
        logger.info(
            "Project %s (uuid=%s) has end_date=%s, grace_period=%d days, effective_end_date=%s",
            project.name,
            project.uuid,
            project.end_date,
            project.get_grace_period_days(),
            project.get_effective_end_date(),
        )
        project_users = (
            project.get_users().exclude(email="").exclude(notifications_enabled=False)
        )
        owners = (
            project.customer.get_users(RoleEnum.CUSTOMER_OWNER)
            .exclude(email="")
            .exclude(notifications_enabled=False)
        )
        users = set(project_users) | set(owners)

        on_project_date, groups = _resource_termination_groups(project)
        project.resources_on_project_date = on_project_date
        project.termination_groups = groups

        for user in users:
            projects_by_recipient[user].append(project)

    for user, projects in projects_by_recipient.items():
        for project in projects:
            project.url = core_utils.format_homeport_link(
                "projects/{project_uuid}/", project_uuid=project.uuid.hex
            )

        for project in projects:
            project.grace_period_days = project.get_grace_period_days()
            project.effective_end_date = project.get_effective_end_date()

        context = {
            "projects": projects,
            "user": user,
            "end_date": end_date,
            "count_projects": len(projects),
            "delta": (end_date - timezone.localdate()).days,
            "resources_follow_project_end": all(
                not project.termination_groups for project in projects
            ),
        }
        logger.info(
            "Sending notification to user %s about %d projects",
            user.email,
            len(projects),
        )
        core_utils.broadcast_mail(
            "marketplace",
            "notification_about_project_ending",
            context,
            [user.email],
        )


def validate_reallocation(
    source_resource,
    limits_to_reallocate,
    targets,
    target_resources,
    may_lower_increase_only=False,
):
    """
    Validate reallocation of resource limits from source to target resources.

    ``target_resources`` maps the UUIDs of the targets the caller may see to
    those resources, already authorized; any other UUID in ``targets`` is
    reported as missing, whether or not a resource has it.
    ``may_lower_increase_only`` lets the caller take capacity from a component
    whose limit may otherwise only grow (see validate_limit_increase_only).
    """

    if not limits_to_reallocate or not targets:
        error_validation("Limits to reallocate and targets cannot be empty.")

    source_limits = validate_source_resource(source_resource)

    derived = derived_limits.derived_components(
        (source_resource.offering.options or {}).get("options")
    )
    increase_only = (
        set()
        if may_lower_increase_only
        else set(increase_only_components(source_resource))
    )
    for component, value in limits_to_reallocate.items():
        if component in increase_only:
            # Moving capacity away lowers the source's limit, which its
            # provider allows only to grow.
            error_validation(
                "The limit of %(component)s can only be increased and cannot "
                "be reallocated to other resources.",
                component=component,
            )
        if component in derived:
            # The server sets it from the resource's order options; moving it
            # would be undone on the target's next limit change.
            error_validation(
                "The limit of %(component)s is calculated from the order form "
                "and cannot be reallocated.",
                component=component,
            )
        validate_source_component(component, value, source_limits)

    target_resource_uuids = [target["resource_uuid"] for target in targets]

    if source_resource.uuid in target_resource_uuids:
        error_validation("Source resource cannot be a target resource.")

    for target_resource in target_resources.values():
        if target_resource.offering != source_resource.offering:
            error_validation(
                "Target resource %(name)s must be from the same offering as the source resource.",
                name=target_resource.name,
            )
        if target_resource.state != ResourceStates.OK:
            error_validation(
                "Target resource %(name)s must be in OK state.",
                name=target_resource.name,
            )

        if orders_utils.check_pending_order_exists(target_resource):
            error_validation(
                "Target resource %(name)s has pending orders.",
                name=target_resource.name,
            )
    found_uuids = set(target_resources)
    missing_uuids = set(target_resource_uuids) - found_uuids
    if missing_uuids:
        error_validation(
            "Target resources with UUIDs %(uuids)s do not exist.",
            uuids=", ".join(str(uuid) for uuid in missing_uuids),
        )

    total_allocated = defaultdict(int)

    for target_data in targets:
        target_uuid = target_data["resource_uuid"]
        target_resource = target_resources.get(target_uuid)
        if not target_resource:
            error_validation(
                "Target resource with UUID %(uuid)s not found.",
                uuid=target_uuid,
            )
        validate_target_allocation(
            target_data, target_resource, source_limits, total_allocated
        )

    # Validate total allocated matches what's being reallocated
    for component, total_to_reallocate in limits_to_reallocate.items():
        total_allocated_for_component = total_allocated.get(component, 0)
        if total_allocated_for_component > total_to_reallocate:
            error_validation(
                "Total allocated %(total)s for component %(component)s "
                "exceeds reallocated amount %(reallocated)s.",
                total=total_allocated_for_component,
                component=component,
                reallocated=total_to_reallocate,
            )
        if total_allocated_for_component < total_to_reallocate:
            error_validation(
                "Total allocated %(total)s for component %(component)s "
                "is less than reallocated amount %(reallocated)s. "
                "All allocated limits must sum to the reallocated amount.",
                total=total_allocated_for_component,
                component=component,
                reallocated=total_to_reallocate,
            )


def validate_source_resource(source_resource):
    if source_resource.state != ResourceStates.OK:
        error_validation("Source resource must be in OK state to reallocate limits.")

    if orders_utils.check_pending_order_exists(source_resource):
        error_validation(
            "Source resource has pending orders. Cannot reallocate limits."
        )

    if not source_resource.limits:
        error_validation("Source resource has no limits to reallocate.")

    source_limits = source_resource.limits
    validate_limits(source_limits, source_resource.offering, source_resource)
    return source_limits


def error_validation(message, **params):
    raise serializers.ValidationError(_(message) % params)


def validate_source_component(component, value, source_limits):
    if component not in source_limits:
        error_validation(
            "Component %(component)s is not present in source resource limits.",
            component=component,
        )

    if value <= 0:
        error_validation(
            "Reallocated limit for %(component)s must be positive.",
            component=component,
        )

    available = source_limits.get(component, 0)

    if value > available:
        error_validation(
            "Cannot reallocate %(value)s of %(component)s. "
            "Source resource only has %(available)s available.",
            value=value,
            component=component,
            available=available,
        )


def validate_target_allocation(
    target_data, target_resource, source_limits, total_allocated
):
    target_uuid = target_data["resource_uuid"]
    allocated_limits = target_data.get("allocated_limits", {})

    if not allocated_limits:
        error_validation(
            "Target resource %(uuid)s has no allocated limits specified.",
            uuid=target_uuid,
        )

    target_limits = target_resource.limits or {}
    validate_limits(target_limits, target_resource.offering, target_resource)

    if set(target_limits.keys()) != set(source_limits.keys()):
        error_validation(
            "Target resource %(name)s must have the same components as the source resource.",
            name=target_resource.name,
        )

    for component, allocated_value in allocated_limits.items():
        if allocated_value <= 0:
            error_validation(
                "Allocated limit for %(component)s in target %(name)s must be positive.",
                component=component,
                name=target_resource.name,
            )

        new_target_limits = target_limits.copy()
        new_target_limits[component] = add_limit_values(
            target_limits.get(component, 0), allocated_value
        )

        try:
            validate_limits(
                new_target_limits, target_resource.offering, target_resource
            )
        except serializers.ValidationError as e:
            error_validation(
                "Target resource %(name)s cannot accept allocated limits for %(component)s: %(error)s",
                name=target_resource.name,
                component=component,
                error=str(e),
            )

        total_allocated[component] = add_limit_values(
            total_allocated[component], allocated_value
        )


def calculate_new_limits(current_limits, allocated_limits, subtract=False):
    """
    Calculate new limits by adding or subtracting delta from current limits.
    """
    new_limits = current_limits.copy() if current_limits else {}

    for component, allocated_value in allocated_limits.items():
        current_value = new_limits.get(component, 0)
        if subtract:
            new_limits[component] = max(
                0, add_limit_values(current_value, -allocated_value)
            )
        else:
            new_limits[component] = add_limit_values(current_value, allocated_value)

    return new_limits


class ResourceViewerScopes:
    """The viewer's roles that decide how a page of resources is rendered.

    ``user_can_see_resource_order_workflow`` and
    ``is_resource_project_only_viewer`` otherwise re-read the viewer's roles
    for every resource they are asked about; a list builds this once per page
    and passes it in. ``resource_ids`` bounds the ResourceProject lookup to the
    page.
    """

    def __init__(self, user, resource_ids):
        self.project_ids = set(get_connected_projects(user))
        self.customer_ids = set(get_connected_customers(user))
        self.offering_ids = set(managers.get_connected_offerings(user))
        self.service_provider_customer_ids = set(
            catalog_models.ServiceProvider.objects.filter(
                id__in=managers.get_connected_serviceproviders(user)
            ).values_list("customer_id", flat=True)
        )
        self.direct_resource_ids = set(managers.get_user_direct_resource_ids(user))
        self.resource_project_resource_ids = set(
            resource_projects_models.ResourceProject.available_objects.filter(
                id__in=managers.get_user_resource_project_ids(user),
                resource_id__in=resource_ids,
            ).values_list("resource_id", flat=True)
        )

    def is_consumer(self, resource) -> bool:
        return (
            resource.project_id in self.project_ids
            or resource.project.customer_id in self.customer_ids
        )

    def is_provider(self, resource) -> bool:
        """Mirrors ``ResourceQuerySet.filter_for_service_provider``."""
        offering = resource.offering
        return (
            offering.customer_id in self.customer_ids
            or offering.customer_id in self.service_provider_customer_ids
            or offering.id in self.offering_ids
        )


def user_can_see_resource_order_workflow(user, resource, scopes=None) -> bool:
    """Return whether ``user`` may see ``order_in_progress`` / ``creation_order``.

    Visible to consumer project/customer members and to service providers with
    access to the resource's offering. Hidden from users whose only connection
    is a direct Resource or ResourceProject role.
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or user.is_support:
        return True
    if scopes is not None:
        return scopes.is_consumer(resource) or scopes.is_provider(resource)
    if resource.project_id in get_connected_projects(user):
        return True
    if resource.project.customer_id in get_connected_customers(user):
        return True
    return (
        resources_models.Resource.objects.filter(pk=resource.pk)
        .filter_for_service_provider(user)
        .exists()
    )


# Resource fields withheld from users that is_resource_project_only_viewer
# matches.
RESOURCE_PROJECT_ONLY_HIDDEN_FIELDS = (
    "limits",
    "current_usages",
    "limit_usage",
    "backend_metadata",
    "report",
    "available_actions",
    "endpoints",
    "options",
    "error_message",
    "username",
)


def is_resource_project_only_viewer(user, resource, scopes=None) -> bool:
    """True when ``user`` can only see ``resource`` via a ResourceProject role.

    Returns False for staff/support, for users with project/customer roles on
    the consuming side, and for users with a direct UserRole on the resource.
    """
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or user.is_support:
        return False
    if scopes is not None:
        return (
            not scopes.is_consumer(resource)
            and resource.id not in scopes.direct_resource_ids
            and resource.id in scopes.resource_project_resource_ids
        )
    project = resource.project
    if get_connected_projects(user).filter(id=project.id).exists():
        return False
    if get_connected_customers(user).filter(id=project.customer_id).exists():
        return False
    if has_user(resource, user):
        return False
    rp_ids = resource_projects_models.ResourceProject.available_objects.filter(
        resource=resource
    ).values_list("id", flat=True)
    if not rp_ids:
        return False
    rp_ct = ContentType.objects.get_for_model(resource_projects_models.ResourceProject)
    return UserRole.objects.filter(
        user=user, is_active=True, content_type=rp_ct, object_id__in=list(rp_ids)
    ).exists()


def holds_reveal_permission(user, resource) -> bool:
    """Whether ``user`` may reveal ``resource``'s unassigned API keys and secret options.

    They must hold RESOURCE.REVEAL_API_KEY through an active role on the
    resource's project or its organization. Read from the roles themselves
    rather than through has_permission, which lets staff through without a
    role and applies a site-wide grant to every object: a revealed key is a
    live credential, so staff and support reach one only as a member, or by
    impersonating one.
    """
    if not user.is_active:
        return False
    project = resource.project
    return (
        UserRole.objects.filter(
            user=user,
            is_active=True,
            role__permissions__permission=PermissionEnum.REVEAL_RESOURCE_API_KEY,
        )
        .filter(
            Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Project
                ),
                object_id=project.id,
            )
            | Q(
                content_type=ContentType.objects.get_for_model(
                    structure_models.Customer
                ),
                object_id=project.customer_id,
            )
        )
        .exists()
    )


def build_resource_team_response(resource, request, users):
    from waldur_mastermind.marketplace.accounts import models as accounts_models
    from waldur_mastermind.marketplace.resource_projects import (
        models as resource_projects_models,
    )
    from waldur_mastermind.marketplace.resources import models as resources_models
    from waldur_mastermind.marketplace.resources import (
        serializers as resources_serializers,
    )

    project = resource.project
    offering = resource.offering

    permissions_qs = get_permissions(project).select_related("role")
    permissions_map = {}
    for perm in permissions_qs:
        if perm.user_id not in permissions_map:
            permissions_map[perm.user_id] = perm

    # A member without a project role is reported with their role on the
    # resource, or else with one held on a resource project of it.
    resource_ct = ContentType.objects.get_for_model(resources_models.Resource)
    resource_roles = (
        UserRole.objects.filter(
            content_type=resource_ct,
            object_id=resource.id,
            is_active=True,
        )
        .exclude(user_id__in=list(permissions_map))
        .select_related("role")
        .order_by("role__name")
    )
    rp_roles = (
        UserRole.objects.filter(
            content_type=ContentType.objects.get_for_model(
                resource_projects_models.ResourceProject
            ),
            object_id__in=resource_projects_models.ResourceProject.available_objects.filter(
                resource=resource
            ).values("id"),
            is_active=True,
        )
        .exclude(user_id__in=list(permissions_map))
        .select_related("role")
        .order_by("role__name")
    )
    for perm in [*resource_roles, *rp_roles]:
        permissions_map.setdefault(perm.user_id, perm)

    offering_users_qs = accounts_models.OfferingUser.objects.filter(
        offering=offering, user__in=users
    )
    offering_users_map = {ou.user_id: ou for ou in offering_users_qs}

    return Response(
        resources_serializers.ProjectUserSerializer(
            instance=users,
            many=True,
            context={
                "project": project,
                "offering": offering,
                "request": request,
                "permissions_map": permissions_map,
                "offering_users_map": offering_users_map,
            },
        ).data,
        status=status.HTTP_200_OK,
    )


def validate_end_date(
    offering: catalog_models.Offering,
    created_date: datetime.date,
    end_date: datetime.date | None = None,
    *,
    start_date: datetime.date | None = None,
    project_end_date: datetime.date | None = None,
) -> None | datetime.date:
    """
    Validate or compute the resource end date based on plugin options.

    Offset base is order ``start_date`` when it is later than ``created_date``
    (delayed provisioning), otherwise ``created_date``. Max and default
    dates are also capped by ``latest_date_for_resource_termination`` and
    ``project_end_date`` when set.

    Raises ValidationError if constraints are violated or configuration is invalid.
    """

    options = cast(dict[str, int | str | None], offering.plugin_options)

    is_required = options.get("is_resource_termination_date_required")
    max_offset = options.get("max_resource_termination_offset_in_days")
    default_offset = options.get("default_resource_termination_offset_in_days")

    latest_date = parse_date(options.get("latest_date_for_resource_termination"))
    today = timezone.localdate()
    offset_base = (
        start_date if start_date and start_date > created_date else created_date
    )

    if end_date:
        if end_date < today:
            raise serializers.ValidationError(
                {"end_date": _("Cannot be earlier than the current date.")}
            )

        if start_date and end_date < start_date:
            raise serializers.ValidationError(
                {"end_date": _("End date cannot be earlier than the start date.")}
            )

        if latest_date and end_date > latest_date:
            raise serializers.ValidationError(
                {"end_date": _("End date exceeds global termination limit.")}
            )
        if project_end_date and end_date > project_end_date:
            raise serializers.ValidationError(
                {
                    "end_date": _(
                        "End date cannot be later than the project end date (%(project_end_date)s)."
                    )
                    % {"project_end_date": project_end_date}
                }
            )
        if isinstance(max_offset, int):
            if end_date > offset_base + datetime.timedelta(days=max_offset):
                raise serializers.ValidationError(
                    {"end_date": _("End date exceeds maximum allowed offset.")}
                )
        return end_date

    if not is_required:
        return

    if not isinstance(default_offset, int):
        raise serializers.ValidationError(
            {"end_date": _("Missing default termination offset configuration.")}
        )

    termination_date = offset_base + datetime.timedelta(days=default_offset)
    caps = [d for d in (latest_date, project_end_date) if d]
    return min([termination_date, *caps]) if caps else termination_date


def get_offering_customers(offering, active_customers):
    resources = resources_models.Resource.objects.filter(
        offering=offering,
        project__customer__in=active_customers,
    )
    customers_ids = resources.values_list("project__customer_id", flat=True)
    return structure_models.Customer.objects.filter(id__in=customers_ids)


def get_offering_projects(offering):
    related_project_ids = (
        resources_models.Resource.objects.filter(offering=offering)
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project", flat=True)
        .distinct()
        .order_by()
    )
    related_projects = structure_models.Project.objects.filter(
        id__in=related_project_ids
    )
    return related_projects


def is_user_related_to_offering(offering, user):
    """Whether ``user`` has an offering account on ``offering``, that is,
    holds a role on a project with a non-terminated resource of it: the
    membership offering accounts are created from. A role held only on a
    resource or on one of its resource projects creates no offering account,
    so it does not count here."""
    connected_projects = get_connected_projects(user)
    return (
        resources_models.Resource.objects.filter(
            offering=offering, project__in=connected_projects
        )
        .exclude(state=ResourceStates.TERMINATED)
        .exists()
    )


def validate_backend_id_uniqueness(backend_id, offering, exclude_resource=None):
    """Check backend_id uniqueness per the offering's scope config. Raises ValidationError if not unique."""
    rules = offering.backend_id_rules or {}
    uniq = rules.get("uniqueness", {})
    scope = uniq.get("scope")
    if not scope:
        return

    include_terminated = uniq.get("include_terminated", True)

    queryset = resources_models.Resource.objects.filter(backend_id=backend_id)

    if not include_terminated:
        queryset = queryset.exclude(state=ResourceStates.TERMINATED)

    if scope == "offering":
        queryset = queryset.filter(offering=offering)
    elif scope == "offering_group":
        if offering.backend_id:
            queryset = queryset.filter(offering__backend_id=offering.backend_id)
        else:
            queryset = queryset.filter(offering=offering)
    elif scope == "service_provider":
        queryset = queryset.filter(offering__customer=offering.customer)
    elif scope == "service_provider_category":
        queryset = queryset.filter(
            offering__customer=offering.customer,
            offering__category=offering.category,
        )
    else:
        return

    if exclude_resource is not None:
        queryset = queryset.exclude(pk=exclude_resource.pk)

    if queryset.exists():
        raise rf_exceptions.ValidationError(
            {"backend_id": "This backend_id is already in use."}
        )


def validate_backend_id(backend_id, offering, exclude_resource=None):
    """Run all backend_id validations. Skips if backend_id is empty."""
    if not backend_id:
        return
    validate_backend_id_format(backend_id, offering)
    validate_backend_id_uniqueness(
        backend_id, offering, exclude_resource=exclude_resource
    )
