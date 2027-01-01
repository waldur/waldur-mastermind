import datetime
import logging
import re
from typing import cast

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Field, Q
from rest_framework import serializers

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.core.mixins import distinct_project_names
from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.utils import PROJECT_MOVED_REASON, move_project
from waldur_mastermind.marketplace.catalog.models import Offering, Plan
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.tasks import (
    notify_consumer_about_pending_order,
    process_order_on_commit,
)

logger = logging.getLogger(__name__)

# A project and the role in it are created together.
SAME_TIME = datetime.timedelta(minutes=1)


def sanitize_allocation_name(name):
    return re.sub(r"[^a-zA-Z0-9\-_]+", "", name)


def get_internal_customer():
    customer_uuid = settings.WALDUR_HPC["INTERNAL_CUSTOMER_UUID"]
    if not customer_uuid:
        logger.debug("Internal customer is not specified.")
        return
    if not is_uuid_like(customer_uuid):
        logger.warning("Internal customer UUID is invalid.")
        return
    try:
        return Customer.objects.get(uuid=customer_uuid)
    except Customer.DoesNotExist:
        logger.warning("Customer with UUID %s is not found", customer_uuid)
        return


def get_external_customer():
    customer_uuid = settings.WALDUR_HPC["EXTERNAL_CUSTOMER_UUID"]
    if not customer_uuid:
        logger.debug("External customer is not specified.")
        return
    if not is_uuid_like(customer_uuid):
        logger.warning("External customer UUID is invalid.")
        return
    try:
        return Customer.objects.get(uuid=customer_uuid)
    except Customer.DoesNotExist:
        logger.warning("Customer with UUID %s is not found", customer_uuid)
        return


def get_offering():
    offering_uuid = settings.WALDUR_HPC["OFFERING_UUID"]
    if not offering_uuid:
        logger.debug("Offering is not specified.")
        return
    if not is_uuid_like(offering_uuid):
        logger.warning("Offering UUID is invalid.")
        return
    try:
        offering = Offering.objects.get(uuid=offering_uuid)
    except Offering.DoesNotExist:
        logger.warning("Offering UUID %s is not found", offering_uuid)
        return

    if not offering.shared:
        logger.warning("Offering is not shared.")
        return

    return offering


def get_plan():
    plan_uuid = settings.WALDUR_HPC["PLAN_UUID"]
    if not plan_uuid:
        logger.debug("Plan is not specified.")
        return
    if not is_uuid_like(plan_uuid):
        logger.warning("Plan UUID is invalid.")
        return
    try:
        return Plan.objects.get(uuid=plan_uuid)
    except Plan.DoesNotExist:
        logger.warning("Plan UUID %s is not found", plan_uuid)
        return


def find_own_project(user: User, customer: Customer, other_customer: Customer):
    """The project this module created for the user, wherever it is now.

    Neither the name nor a role in it makes a project theirs: others can give
    their project any name, and a role in it to anyone. Here the role comes
    with the project and without a person who grants it.
    """
    roles = UserRole.objects.filter(
        user=user,
        role=ProjectRole.ADMIN,
        content_type=ContentType.objects.get_for_model(Project),
        created_by=None,
        source="",
    )
    # Revoked roles too: moving a project revokes them.
    granted: dict[int, list[datetime.datetime]] = {}
    for project_id, created in roles.values_list("object_id", "created"):
        granted.setdefault(project_id, []).append(created)
    # An awarded project gets its roles the same way.
    projects = Project.objects.filter(
        id__in=granted,
        customer__in=(customer, other_customer),
        name__startswith=user.username,
        proposal=None,
    )
    name = re.compile(re.escape(user.username) + r"( \(\d+\))?")
    own = [
        project
        for project in projects
        if name.fullmatch(project.name)
        and any(
            abs(created - project.created) < SAME_TIME
            for created in granted[project.pk]
        )
    ]
    own.sort(
        key=lambda project: (
            project.is_removed,
            project.customer_id != customer.pk,
            project.pk,
        )
    )
    return own[0] if own else None


def lost_role_by_move(user: User, project: Project) -> bool:
    """Whether the user's role in their project ended because the project moved,
    and not because somebody removed them or it expired."""
    role = ProjectRole.ADMIN
    if project.has_user(user, role):
        return False
    last = (
        UserRole.objects.filter(
            # An organization's copy of the role counts as the role.
            Q(role=role) | Q(role__template=role),
            user=user,
            content_type=ContentType.objects.get_for_model(Project),
            object_id=project.pk,
        )
        # Revoking a role sets its expiration time to now.
        .order_by("-expiration_time", "-pk")
        .first()
    )
    return last is not None and last.revoke_reason == PROJECT_MOVED_REASON


def has_left(user: User, project: Project) -> bool:
    """Whether the user is out of their project, until somebody adds them again."""
    # A deleted project keeps the role of a user who was inactive at the time.
    return project.is_removed or not (
        project.has_user(user, ProjectRole.ADMIN) or lost_role_by_move(user, project)
    )


def get_or_create_project(
    customer: Customer, user: User, wrong_customer: Customer
) -> Project | None:
    project = find_own_project(user, customer, wrong_customer)
    if project is not None:
        if has_left(user, project):
            logger.info(
                "User %s is no longer an admin of their HPC project %s and is not "
                "added again.",
                user.uuid.hex,
                project.uuid.hex,
            )
            return None
        if project.customer_id != customer.pk:
            # user has changed and has led to a change in INTERNAL/EXTERNAL decision
            move_project(project, customer)
        return project

    limit = cast(int, cast(Field, Project._meta.get_field("name")).max_length)
    taken = Project.available_objects.filter(customer=customer)
    name = next(
        candidate
        for candidate in distinct_project_names(user.username, user.username, limit)
        if not taken.filter(name=candidate).exists()
    )
    with transaction.atomic():
        project = Project.objects.create(customer=customer, name=name)
        if project.add_user_or_skip(user, ProjectRole.ADMIN) is None:
            # Without the role the project would not be found the next time, and
            # every login would create one more.
            transaction.set_rollback(True)
            logger.warning(
                "No HPC project is created for user %s, who cannot be its admin.",
                user.uuid.hex,
            )
            return None
    return project


def get_or_create_order(project: Project, user, offering, plan, limits=None):
    limits = limits or {}

    order_ids = Order.objects.filter(offering=offering).values_list("id", flat=True)

    order = (
        Order.objects.filter(
            project=project,
            created_by=user,
            state__in=(
                OrderStates.DONE,
                OrderStates.PENDING_CONSUMER,
                OrderStates.PENDING_PROVIDER,
                OrderStates.EXECUTING,
            ),
            id__in=order_ids,
        )
        .order_by("created")
        .last()
    )
    if order:
        if order.state in [
            OrderStates.PENDING_CONSUMER,
            OrderStates.PENDING_PROVIDER,
            OrderStates.EXECUTING,
        ]:
            return order, False
        if order.state == OrderStates.DONE:
            if order.resource.state != ResourceStates.ERRED:
                return order, False

    name = sanitize_allocation_name(user.username)

    # The HPC settings decide what is ordered, and the order goes straight
    # to execution: only the unique-option lock and pricing apply.
    # Runs on login: a refused order is logged and left out, so it neither
    # fails the account's sign-in nor stops the other orders.
    try:
        order = orders_services.place_order(
            project=project,
            offering=offering,
            actor=orders_services.OrderActor.system(user),
            plan=plan,
            limits=limits,
            attributes={"name": name},
            state=OrderStates.EXECUTING,
            end_date=None,
            skip=orders_services.OrderCheckSkip.DECIDED_ELSEWHERE,
        )
    except serializers.ValidationError as error:
        logger.warning(
            "The HPC allocation order of offering %s for project %s is refused: %s",
            offering.uuid.hex,
            project.uuid.hex,
            orders_services.refusal_text(error),
        )
        return None, False

    return order, True


def check_user(user, affiliations, email_patterns):
    logger.info(
        "Checking user %s for internal/external belonging. "
        "User's affiliations: %s, affiliations: %s, email patterns: %s",
        user,
        user.affiliations,
        affiliations,
        email_patterns,
    )
    if set(user.affiliations or []) & set(affiliations):
        return True

    return any(re.match(pattern, user.email) for pattern in email_patterns)


def is_internal_user(user):
    is_internal = check_user(
        user,
        settings.WALDUR_HPC["INTERNAL_AFFILIATIONS"],
        settings.WALDUR_HPC["INTERNAL_EMAIL_PATTERNS"],
    )

    if is_internal:
        logger.info("The user %s is internal one", user)

    return is_internal


def is_external_user(user):
    if is_internal_user(user):
        return False

    is_external = check_user(
        user,
        settings.WALDUR_HPC["EXTERNAL_AFFILIATIONS"],
        settings.WALDUR_HPC["EXTERNAL_EMAIL_PATTERNS"],
    )

    if is_external:
        logger.info("The user %s is external one", user)

    return is_external


def provision(
    user: User,
    customer: Customer,
    other_customer: Customer,
    offering: Offering,
    plan: Plan,
    limits: dict,
) -> Order | None:
    """The allocation order placed for the user now, if there was none yet."""
    with transaction.atomic():
        # Two saves of a user at the same time, such as two logins, would both
        # find no project or order, and each would create one.
        User.all_objects.select_for_update(no_key=True).filter(pk=user.pk).first()

        project = get_or_create_project(customer, user, other_customer)
        if not project:
            return None
        if lost_role_by_move(user, project):
            project.add_user_or_skip(user, ProjectRole.ADMIN)
        # Somebody may have removed the user just now, or their organization
        # may not allow the role.
        if not project.has_user(user, ProjectRole.ADMIN):
            return None

        order, order_created = get_or_create_order(
            project, user, offering, plan, limits=limits
        )
        return order if order_created else None


def handle_new_user(sender, instance: User, created=False, **kwargs):
    if not settings.WALDUR_HPC["ENABLED"] or get_skip_side_effects():
        return

    user = instance

    internal_customer = get_internal_customer()
    if not internal_customer:
        return

    external_customer = get_external_customer()
    if not external_customer:
        return

    offering = get_offering()
    if not offering:
        return

    plan = get_plan()
    if not plan:
        return

    if plan.offering != offering:
        logger.warning("Plan does not match offering.")
        return

    if is_internal_user(user):
        order = provision(
            user,
            internal_customer,
            external_customer,
            offering,
            plan,
            settings.WALDUR_HPC["INTERNAL_LIMITS"],
        )
        if order:
            process_order_on_commit(order, user)
        return

    if is_external_user(user):
        order = provision(
            user,
            external_customer,
            internal_customer,
            offering,
            plan,
            settings.WALDUR_HPC["EXTERNAL_LIMITS"],
        )
        if order:
            transaction.on_commit(
                lambda: notify_consumer_about_pending_order.delay(order.uuid)
            )
