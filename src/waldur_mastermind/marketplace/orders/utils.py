import functools
import logging
import traceback

from django.db.models import (
    QuerySet,
)
from django.utils import timezone

from waldur_core.configuration import config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    get_users_with_permission,
)
from waldur_core.structure import permissions as structure_permissions
from waldur_mastermind.marketplace import model_lists, plugins
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog.options import secret_options
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.catalog.secret_options import (
    OrderNotificationSecretOptions,
)
from waldur_mastermind.marketplace.enums import (
    SUPPORT_OFFERING,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.option_registry import (
    OptionSchema,
    strip_hidden_options,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_rules
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import flag_attribution
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)


def get_order_processor(order: orders_models.Order):
    offering = order.resource.offering

    if order.type == OrderTypes.CREATE:
        return plugins.manager.get_processor(offering.type, "create_resource_processor")

    elif order.type == OrderTypes.UPDATE:
        return plugins.manager.get_processor(offering.type, "update_resource_processor")

    elif order.type == OrderTypes.TERMINATE:
        return plugins.manager.get_processor(offering.type, "delete_resource_processor")

    elif order.type == OrderTypes.RESTORE:
        return plugins.manager.get_processor(offering.type, "create_resource_processor")


def process_order(order: orders_models.Order, user):
    # The order may have been canceled or failed since it was queued, and the
    # processor does not look at the state, so without this it would still push
    # a finished order. The task loads the order fresh, but a caller may pass an
    # instance read before the order finished, so read the state again here.
    # Only the state: a full refresh would drop the relations the caller has
    # loaded and any values it has not saved.
    order.refresh_from_db(fields=["state"])
    if order.state in OrderStates.TERMINAL_STATES:
        logger.info(
            "Skipping order %s (ID: %s) because it is already %s.",
            order,
            order.id,
            order.get_state_display(),
        )
        return

    if (
        order.state != OrderStates.EXECUTING
        and order.state in OrderStates.PENDING_STATES
    ):
        orders_services.start_order_execution(order=order, actor=user)

    processor = get_order_processor(order)
    if not processor:
        orders_services.fail_order(
            order_or_resource=order,
            error_message="Skipping order processing because processor is not found.",
            skip_if_finished=True,
            resource_erred=True,
        )
        return

    try:
        processor(order).process_order(user)
    except Exception as e:
        # Here it is necessary to catch all exceptions.
        # If this is not done, then the order will remain in the executed status.
        order.refresh_from_db()
        tb = traceback.format_exc()

        # exc_info=True emits the full traceback to the log stream (Loki); the
        # DB only keeps order.error_traceback, which operators cannot see while
        # triaging from logs. The order __str__ already carries type/offering/
        # created_by context.
        logger.error(
            f"Error processing order {order}. Order ID: {order.id}. Exception: {e}.",
            exc_info=True,
        )
        if order.state in OrderStates.PENDING_STATES:
            orders_services.fail_order(
                order_or_resource=order,
                error_message=str(e),
                error_traceback=tb,
                skip_if_finished=True,
                resource_erred=True,
            )


def get_order_url(order):
    return core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid.hex,
        project_uuid=order.project.uuid,
    )


def resource_options_from_attributes(offering, attributes):
    """A new resource's options: the values of the offering's resource options
    found in the ordered attributes, on every model unless it chose one, and
    without the values of options those attributes hide. Paired resource
    options take the values their order option produces, and types that
    restrict seeding (cidr, ipsec_vpn_config, resource_reference) only take
    what their order option checked. A secret option's value is never copied:
    it is stored against the resource (see secret_options)."""
    resource_options = OptionSchema.of_resource(offering).options
    order_options = OptionSchema.of_order(offering).options
    attributes = attributes or {}
    options = strip_hidden_options(
        resource_options,
        model_lists.with_default_selection(
            offering,
            {
                **{
                    key: attributes[key]
                    for key in resource_options
                    if key in attributes
                    and not option_types.is_paired_resource_option(
                        resource_options[key]
                    )
                    and option_types.can_seed_resource_option(
                        resource_options[key], order_options.get(key)
                    )
                },
                # Taken from the validated cluster configuration only, never
                # from an attribute of the same name, which nothing checked.
                **option_types.ordered_resource_values(resource_options, attributes),
            },
        ),
    )
    return secret_options.strip_secrets(offering, options)


def copy_order_options_to_resource(order):
    """Set a created resource's options from its order's current values.

    The values are copied when the order is placed; an order changed since
    (edited while pending, or by the provider at approval) must not leave the
    resource with the value it was first ordered with.
    """
    resource = order.resource
    if not resource:
        return
    if OptionSchema.of_resource(order.offering):
        options = resource_options_from_attributes(order.offering, order.attributes)
    elif catalog_releases.release_of(order.attributes) != catalog_releases.release_of(
        resource.options
    ):
        options = catalog_releases.without_release(resource.options)
    else:
        return
    # The release ordered is not one of the offering's options.
    resource.options = (
        catalog_releases.with_ordered_release(options, order.attributes) or {}
    )
    resource.save(update_fields=["options"])


def resource_attributes_from_order(order):
    """What a create order's resource holds as ``attributes``: the order form values.

    Who holds the resource's flags is not an order form value: the resource
    keeps what is recorded on it. That is read from the database, because
    ``order.resource`` may have been loaded before a policy or the grace period
    recorded it. Call it with the resource's row locked, or an entry recorded
    before the caller saves the result is lost.
    """
    attributes = flag_attribution.without_entries(dict(order.attributes or {}))
    entries = flag_attribution.get_entries(
        resources_models.Resource.objects.filter(pk=order.resource.pk)
        .values_list("attributes", flat=True)
        .first()
    )
    if entries:
        attributes[flag_attribution.ATTRIBUTION_KEY] = entries
    return attributes


def copy_order_attributes_to_resource(order):
    """Set a created resource's attributes from its create order's current values.

    Like copy_order_options_to_resource, for the order form values: they are
    copied when the order is placed, and a value changed since (edited while
    pending, or by the provider at approval) must replace the ordered one on
    the resource too. Otherwise the resource keeps holding a value its order no
    longer asks for, and a unique option counts it as taken. They are replaced,
    not merged, so a value the change dropped does not stay behind.
    """
    resource = order.resource
    if not resource:
        return
    resource.attributes = resource_attributes_from_order(order)
    resource.save(update_fields=["attributes"])


# Written by the renew action, and by a quoted limit change; a renewal is
# dated and invoiced from them, and a limit change shows what it is charged.
RENEWAL_ORDER_ATTRIBUTES = (
    "action",
    "old_limits",
    "old_end_date",
    "paid_up_end_date",
    "new_end_date",
    "extension_months",
    "unit_prices",
    "cost_lines",
)


def keep_renewal_order_attributes(order, attributes):
    """Return attributes sent for an update order with its renewal keys as stored.

    An edit or a provider's approval can neither change a renewal's terms nor
    add them to another update order.
    """
    if order.type != OrderTypes.UPDATE or not isinstance(attributes, dict):
        return attributes
    stored = order.attributes or {}
    kept = {
        key: value
        for key, value in attributes.items()
        if key not in RENEWAL_ORDER_ATTRIBUTES
    }
    kept.update({key: stored[key] for key in RENEWAL_ORDER_ATTRIBUTES if key in stored})
    return kept


def format_limits_list(components_map, limits):
    def format_label(key):
        component = components_map.get(key)
        if component is None:
            return key
        return component.name or component.type

    return ", ".join(f"{format_label(key)}: {value}" for key, value in limits.items())


def format_order_attributes(order) -> list[tuple[str, str]]:
    """
    Label/value pairs of the order attributes, labelled as in the offering form.

    Attributes declared secret by the plugin are left out.
    """
    options = OptionSchema.of_order(order.offering).options
    result = []
    for key, value in order.safe_attributes.items():
        option = options.get(key) or {}
        result.append((option.get("label") or key, value))
    return result


def format_order_limits(order) -> list[tuple[str, str]]:
    """Label/value pairs of the order limits, with the measured unit appended."""
    components_map = order.offering.get_limit_components(order.plan)
    result = []
    for key, value in (order.limits or {}).items():
        component = components_map.get(key)
        if component is None:
            result.append((key, str(value)))
            continue
        result.append(
            (
                component.name or component.type,
                f"{value} {component.measured_unit}".strip(),
            )
        )
    return result


def get_order_processing_user(order: orders_models.Order, system_robot=None):
    """The identity an order is carried out under.

    ``processors.send_request`` replays the plugin's own viewset as this user,
    so DRF's permission classes and serializer querysets apply to them -- the
    delete leg in particular enforces ``is_administrator`` on the project.
    Whoever placed an order themselves necessarily holds a role there.

    An order placed automatically records in ``created_by`` the person it is
    *for*, which grants them nothing: a call can name its applicant, or a
    grants office that holds no project role at all. Those are carried out
    with system authority instead, as they were before the author was
    recorded -- whoever is named, so that provisioning does not quietly
    depend on whether that person happens to be staff.

    ``system_robot`` lets a sweep resolve the robot once and hand it in:
    ``get_system_robot`` is a ``get_or_create``, so a batch of orders would
    otherwise pay a query each.
    """
    if order.placed_automatically:
        return system_robot or core_utils.get_system_robot()
    return order.created_by


def order_should_not_be_reviewed_by_provider(order: orders_models.Order):
    return offering_skips_provider_review(
        order.offering, order.consumer_reviewed_by or order.created_by
    )


def order_waits_for_project_start(order: orders_models.Order) -> bool:
    """The order's project starts in the future, so nothing is done yet."""
    start = order.project.start_date
    return bool(start and start > timezone.localdate())


def order_waits_for_start_date(order: orders_models.Order) -> bool:
    """The order asks to be processed later, and the deployment allows it."""
    return bool(
        config.ENABLE_ORDER_START_DATE
        and order.start_date
        and order.start_date > timezone.localdate()
    )


def next_order_state(
    order: orders_models.Order, provider_reviewed: bool = False
) -> int:
    """Where an order goes once the reviews it has had are behind it.

    Every path out of a review -- placement with no consumer review, consumer
    approval, the project starting, provider approval -- asks this, so the
    order's own start date and the deployment switch for it are honoured the
    same way whichever path the order took. ``provider_reviewed`` is true only
    on the way out of provider review: the project-start wait and provider
    review come before it.
    """
    if not provider_reviewed:
        if order_waits_for_project_start(order):
            return OrderStates.PENDING_PROJECT
        if not order_should_not_be_reviewed_by_provider(order):
            return OrderStates.PENDING_PROVIDER
    if order_waits_for_start_date(order):
        return OrderStates.PENDING_START_DATE
    return OrderStates.EXECUTING


class ProviderReviewFacts:
    """The facts ``order_rules.PROVIDER_RULES`` read, for an order on
    ``offering`` approved on the consumer side by ``user``."""

    def __init__(self, offering: catalog_models.Offering, user):
        self.offering = offering
        self.user = user
        self.offering_type = offering.type

    @functools.cached_property
    def auto_approve_remote_orders(self):
        return LifecyclePluginOptions.of(self.offering).auto_approve_remote_orders

    @functools.cached_property
    def approver_owns_provider(self):
        return bool(
            self.offering.customer
            and structure_permissions._has_owner_access(
                self.user, self.offering.customer
            )
        )

    @functools.cached_property
    def approver_manages_offering(self):
        return bool(
            self.offering.customer
            and structure_permissions._has_service_manager_access(
                self.user, self.offering.customer
            )
            and self.offering.has_user(self.user)
        )

    @functools.cached_property
    def auto_approve_marketplace_script(self):
        # Off means every order is reviewed, by owners and staff too.
        return self.offering.plugin_options.get("auto_approve_marketplace_script", True)


def offering_skips_provider_review(offering: catalog_models.Offering, user):
    """Whether an order on ``offering`` approved on the consumer side by
    ``user`` goes on without the provider reviewing it: the routing of
    ``order_should_not_be_reviewed_by_provider``. The first rule of
    ``order_rules.PROVIDER_RULES`` that holds decides."""
    skips, _ = order_rules.decide(
        order_rules.PROVIDER_RULES, ProviderReviewFacts(offering, user)
    )
    return skips


def offering_orders_need_provider_action(
    offering: catalog_models.Offering, user
) -> bool:
    """Whether a person at the provider acts on every order on ``offering``
    approved on the consumer side by ``user`` before its resource is
    provided: the provider reviews the order (``offering_skips_provider_review``
    -- site agent and Basic offerings; Remote ones without
    ``auto_approve_remote_orders`` unless ``user`` is the provider's owner or
    service manager, which any staff user, the system robot among them, is;
    Script ones with ``auto_approve_marketplace_script`` off), or the order is
    fulfilled through a helpdesk ticket whose resolution decides it (Support
    offerings).

    An automatic allocation decision guarded by the provider fulfilment relies
    on this for each accepted offering of its call.
    """
    if offering.type == SUPPORT_OFFERING:
        return True
    return not offering_skips_provider_review(offering, user)


def get_consumer_approvers(order):
    """Users to tell of an order awaiting the consumer's approval: those who
    may approve it, mail-eligible only."""
    users = User.objects.none()

    if config.NOTIFY_STAFF_ABOUT_APPROVALS:
        users |= User.objects.filter(is_staff=True, is_active=True)

    users |= get_users_with_permission(
        order.project.customer, PermissionEnum.APPROVE_ORDER
    )

    users |= get_users_with_permission(order.project, PermissionEnum.APPROVE_ORDER)

    return users.distinct().exclude(email="").exclude(notifications_enabled=False)


def get_resource_end_date_approvers(resource):
    """Everyone who may decide a resource end date change request, as users,
    mail-eligible only, one mail per account (as the old address query sent:
    it was distinct per account, not per address).

    Mirrors user_can_approve_resource_end_date_change_request: whoever holds
    SET_RESOURCE_END_DATE on the resource's project or its customer. Which roles
    carry that permission is set per deployment, so recipients follow it rather
    than a fixed role such as customer owner.

    Staff may approve too, but are not emailed: like project end date change
    requests, these are the consumer organisation's own decision.
    """
    users = get_users_with_permission(
        resource.project.customer, PermissionEnum.SET_RESOURCE_END_DATE
    ) | get_users_with_permission(
        resource.project, PermissionEnum.SET_RESOURCE_END_DATE
    )

    return list(
        users.distinct()
        .exclude(email="")
        .exclude(notifications_enabled=False)
        .order_by("id")
    )


def get_provider_approvers(order):
    """Users to tell of an order awaiting the provider's approval: those who
    may approve it, mail-eligible only."""
    users = User.objects.none()

    if config.NOTIFY_STAFF_ABOUT_APPROVALS:
        users |= User.objects.filter(is_staff=True, is_active=True)

    provider_customer = order.offering.customer
    users |= get_users_with_permission(provider_customer, PermissionEnum.APPROVE_ORDER)

    service_provider = catalog_models.ServiceProvider.objects.filter(
        customer=provider_customer
    ).first()
    if service_provider:
        users |= get_users_with_permission(
            service_provider, PermissionEnum.APPROVE_ORDER
        )

    users |= get_users_with_permission(order.offering, PermissionEnum.APPROVE_ORDER)

    return users.distinct().exclude(email="").exclude(notifications_enabled=False)


def _get_users_holding_roles(scope, role_names) -> QuerySet:
    user_ids = UserRole.objects.filter(
        is_active=True, scope=scope, role__name__in=role_names
    ).values_list("user_id", flat=True)
    return User.objects.filter(id__in=user_ids)


def get_new_order_notification_recipients(order) -> list:
    """Recipients configured on the offering to be notified about a new order:
    users, then addresses.

    Explicit addresses are taken as configured: there is no user behind them, so
    they cannot be filtered by notifications_enabled. Role names are resolved on
    the provider organization and on the offering itself, and the users behind
    them are filtered like in get_provider_approvers. An explicit address that
    is also such a user's is mailed to the user alone.
    """
    notification_options = OrderNotificationSecretOptions.of(order.offering)
    emails = set(notification_options.order_notification_emails)
    role_names = list(notification_options.order_notification_roles)

    users = []
    if role_names:
        holders = _get_users_holding_roles(
            order.offering.customer, role_names
        ) | _get_users_holding_roles(order.offering, role_names)
        # One account per address, the first by id: accounts that share an
        # address get the mail once, as when this returned addresses.
        by_address: dict[str, User] = {}
        for user in (
            holders.distinct()
            .exclude(email="")
            .exclude(notifications_enabled=False)
            .order_by("id")
        ):
            by_address.setdefault(user.email.lower(), user)
        users = sorted(by_address.values(), key=lambda user: (user.email, user.id))

    user_emails = {user.email.lower() for user in users}
    return users + sorted(email for email in emails if email.lower() not in user_emails)


def get_pending_consumer_terminate_order(resource):
    return (
        orders_models.Order.objects.filter(
            resource=resource,
            type=OrderTypes.TERMINATE,
            state=OrderStates.PENDING_CONSUMER,
        )
        .select_related("offering", "project__customer")
        .order_by("-created")
        .first()
    )
