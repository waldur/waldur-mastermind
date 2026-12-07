import logging
import re
from typing import cast

from django.conf import settings
from django.db import transaction
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.core.utils import is_uuid_like
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.utils import move_project
from waldur_mastermind.marketplace.catalog.models import Offering, Plan
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.tasks import (
    notify_consumer_about_pending_order,
    process_order_on_commit,
)

logger = logging.getLogger(__name__)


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


def get_or_create_project(customer: Customer, user: User, wrong_customer: Customer):
    try:
        return cast(Project, Project.objects.get(name=user.username, customer=customer))
    except Project.MultipleObjectsReturned:
        logger.warning("Multiple projects with the same name %s exist.", user.username)
        return
    except Project.DoesNotExist:
        try:
            # user has changed and has led to a change in INTERNAL/EXTERNAL decision
            project = cast(
                Project,
                Project.objects.get(name=user.username, customer=wrong_customer),
            )
            move_project(project, customer)
            return project
        except Project.DoesNotExist:
            pass

        project = cast(
            Project, Project.objects.create(customer=customer, name=user.username)
        )
        project.add_user_or_skip(user, ProjectRole.ADMIN)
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


def handle_new_user(sender, instance: User, created=False, **kwargs):
    if not settings.WALDUR_HPC["ENABLED"]:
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
        project = get_or_create_project(internal_customer, user, external_customer)

        if not project:
            return
        # assure that user has permissions connected with the project
        if not project.has_user(user, ProjectRole.ADMIN):
            project.add_user_or_skip(user, ProjectRole.ADMIN)

        order, order_created = get_or_create_order(
            project,
            user,
            offering,
            plan,
            limits=settings.WALDUR_HPC["INTERNAL_LIMITS"],
        )

        if not order or not order_created:
            return
        process_order_on_commit(order, user)
        return

    if is_external_user(user):
        project = get_or_create_project(external_customer, user, internal_customer)

        if not project:
            return

        # assure that user has permissions connected with the project
        if not project.has_user(user, ProjectRole.ADMIN):
            project.add_user_or_skip(user, ProjectRole.ADMIN)

        order, order_created = get_or_create_order(
            project,
            user,
            offering,
            plan,
            limits=settings.WALDUR_HPC["EXTERNAL_LIMITS"],
        )

        if not order or not order_created:
            return

        transaction.on_commit(
            lambda: notify_consumer_about_pending_order.delay(order.uuid)
        )
