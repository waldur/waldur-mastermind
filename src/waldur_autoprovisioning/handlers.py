import logging
from typing import cast

from django.db import transaction
from rest_framework import serializers

from waldur_autoprovisioning.models import ProvisionedProject, Rule
from waldur_autoprovisioning.reconciliation import (
    find_project,
    get_resolved_name,
    has_provisioned_project,
    reconcile_autoprovisioned_roles,
    resolve_customer,
)
from waldur_core.core import identity_events
from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.core.models import User
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.tasks import process_order_on_commit
from waldur_mastermind.marketplace.resources import utils as resources_utils

logger = logging.getLogger(__name__)


def rename_component_type(offering, old_type: str, new_type: str) -> None:
    """Carry a component type rename into the limits the rules order on the
    offering's plans. Registered with ``dependents.register_component_renamer``,
    so it runs in the transaction that renames the component."""
    dependents.rename_component_key(
        Rule.objects.filter(plan__offering=offering), "plan_limits", old_type, new_type
    )


def get_or_create_project(rule: Rule, user: User, customer: Customer) -> Project:
    """Find or create the project this rule provisions for the user.

    Role grants are deliberately *not* made here — they are issued by
    :func:`~waldur_autoprovisioning.reconciliation.reconcile_autoprovisioned_roles`
    once the project exists, so that every rule-issued grant is tagged with the
    rule's provenance through a single code path.
    """
    project, name = find_project(rule, user, customer)
    if project is None:
        # Users of an organization take turns, so that each finds the project
        # the one before them created, and none gets a name already taken.
        Customer.objects.select_for_update(no_key=True).filter(pk=customer.pk).first()
        project, name = find_project(rule, user, customer)
    created = project is None
    if project is None:
        project = Project.available_objects.create(customer=customer, name=name)

    if rule.names_projects_by_user:
        records = ProvisionedProject.objects.filter(user=user, project=project)
        # A project found by a role in it was not created for the user.
        if created or (records.exists() and not records.filter(rule=rule).exists()):
            ProvisionedProject.objects.create(
                rule=rule,
                user=user,
                project=project,
                resolved_name=get_resolved_name(rule, user),
                project_name=project.name,
            )
    return project


def get_or_create_order(
    project: Project, user, offering, plan, limits=None, attributes: dict | None = None
):
    limits = limits or {}
    attributes = attributes or {}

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

    name = resources_utils.generate_resource_name(project, offering)
    attributes.update({"name": name})

    # A provisioning rule decided what is ordered, and the order goes
    # straight to execution: only the unique-option lock and pricing apply.
    # Runs on login: a refused order is logged and left out, so it neither
    # fails the account's sign-in nor stops the other orders.
    try:
        order = orders_services.place_order(
            project=project,
            offering=offering,
            actor=orders_services.OrderActor.system(user),
            plan=plan,
            limits=limits,
            attributes=attributes,
            state=OrderStates.EXECUTING,
            end_date=None,
            skip=orders_services.OrderCheckSkip.DECIDED_ELSEWHERE,
        )
    except serializers.ValidationError as error:
        logger.warning(
            "The order of offering %s that a provisioning rule places for project %s is refused: %s",
            offering.uuid.hex,
            project.uuid.hex,
            orders_services.refusal_text(error),
        )
        return None, False

    return order, True


def handle_new_user(sender, instance: User, created=False, **kwargs):
    """Provision projects and orders when an account first appears.

    Only on creation. This used to run on every ``User.save()`` — including the
    attribute sync of an ordinary login — which meant editing a profile could
    materialise projects. Ongoing re-evaluation of the *roles* a rule asserts is
    handled by ``reconcile_autoprovisioned_roles``, called from the identity
    synchronisation paths where fresh claims actually arrive.
    """
    if not created or get_skip_side_effects():
        return

    provision_for_user(instance)


def handle_identity_synced(event: identity_events.UserIdentitySynced):
    """Apply the rules to an existing account after identity data is refreshed.

    Skipped for a freshly created account: ``handle_new_user`` has already run
    the full provisioning pass, reconciliation included.

    An existing account gets the project of each matching rule the first time
    it matches that rule. Reconciliation alone only grants roles on projects
    that already exist, so a rule created after the account could never give
    it a project.
    """
    if event.created:
        return

    provision_for_user(event.user, skip_provisioned=True)


def provision_for_user(user: User, skip_provisioned: bool = False):
    """Run every matching rule for a user: projects, orders, then role grants.

    With ``skip_provisioned``, rules that have already provisioned their project
    for the user are skipped (see ``has_provisioned_project``). A repeat login
    then orders no second resource, and a project someone deleted is not
    recreated.
    """
    if not Rule.objects.exists():
        return
    with transaction.atomic():
        # Two logins at the same time would both find no project or order, and
        # each would create one.
        User.all_objects.select_for_update(no_key=True).filter(pk=user.pk).first()
        _provision_for_user(user, skip_provisioned)


def _provision_for_user(user: User, skip_provisioned: bool):
    # In one order for everyone, as each may lock its organization.
    rules = sorted(
        cast(list[Rule], Rule.get_objects_by_user_patterns(user)),
        key=lambda rule: rule.pk,
    )

    for rule in rules:
        resolution = resolve_customer(rule, user)
        if resolution.customer is None:
            logger.warning(
                "Rule '%s' (id=%s) matched user '%s' (id=%s) but resolves no "
                "organization: %s",
                rule.name,
                rule.pk,
                user.username,
                user.pk,
                resolution.block_reason,
            )
            continue

        if not rule.create_project:
            # Organization-level rule: the customer role is granted by the
            # reconciliation pass below.
            continue

        if skip_provisioned and has_provisioned_project(
            rule, user, resolution.customer
        ):
            continue

        project = get_or_create_project(rule, user, resolution.customer)

        if rule.plan:
            plan = rule.plan
            attributes = rule.plan_attributes
            limits = rule.plan_limits

            order, order_created = get_or_create_order(
                project, user, plan.offering, plan, limits, attributes
            )

            # continue, not return: an already-provisioned order for one rule
            # must not stop the remaining rules — nor the role reconciliation
            # that follows the loop.
            if not order or not order_created:
                continue

            process_order_on_commit(order, user)

    # Grants happen last and in one place, so every rule-issued role carries the
    # rule's provenance and any project created above is already visible. This
    # runs even when no rule matches: on login that is exactly when a rule that
    # stopped matching has to revoke.
    reconcile_autoprovisioned_roles(user)
