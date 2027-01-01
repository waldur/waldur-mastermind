"""Reconcile the roles auto-provisioning rules assert for a user.

Rules used to be grant-only: a matching user gained a role and nothing ever took
it away, which put them at odds with inbound SCIM, where a group membership PUT
revokes what the identity provider no longer asserts. This module closes that
gap for rules that opt in via ``Rule.revoke_when_unmatched``.

The safety property that makes automatic revocation acceptable is
``UserRole.source``: reconciliation only ever revokes rows tagged with the
``grant_source`` of a rule it is currently evaluating. A grant made by a person
carries an empty source and is untouchable here, even when it happens to name
the same (user, scope, role) triple as a rule.

Naming note: :func:`reconcile_autoprovisioned_roles` is deliberately not called
``reconcile_user_roles`` — ``waldur_core.permissions.tasks`` already owns that
name for reconciliation against ``RoleAvailability``, which is a different thing.
"""

import datetime
import logging
from dataclasses import dataclass
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.db.models import Field, Q
from rest_framework.exceptions import ValidationError

from waldur_autoprovisioning.models import GRANT_SOURCE_PREFIX, ProvisionedProject, Rule
from waldur_core.core.mixins import distinct_project_names
from waldur_core.core.models import User
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import check_grant_policy
from waldur_core.structure.models import Customer, Project
from waldur_mastermind.marketplace.orders.models import Order

logger = logging.getLogger(__name__)

GRANT_REASON = "Auto-provisioning rule '{name}' matched the user"
REVOKE_REASON_PREFIX = "Auto-provisioning rule "
REVOKE_REASON = REVOKE_REASON_PREFIX + "'{name}' no longer matches the user"


@dataclass(frozen=True)
class CustomerResolution:
    """Outcome of working out which organization a rule applies to for a user."""

    customer: Customer | None
    block_reason: str = ""
    candidates: tuple = ()
    ambiguous: bool = False
    lookup_performed: bool = False


def resolve_customer(rule: Rule, user: User) -> CustomerResolution:
    """Which organization does ``rule`` target for ``user``?

    Either the rule's own customer, or — with
    ``use_user_organization_as_customer_name`` — the organization whose name
    equals the user's ``organization`` claim. Shared by the provisioning
    handler, the dry-run evaluator and reconciliation so all three agree on
    the verdict and on the wording of the reason.
    """
    if not rule.use_user_organization_as_customer_name:
        if not rule.customer:
            return CustomerResolution(
                None,
                block_reason=(
                    "Rule has no organization configured and "
                    "use_user_organization_as_customer_name is disabled."
                ),
            )
        return CustomerResolution(rule.customer)

    if not user.should_protect_user_details:
        return CustomerResolution(
            None,
            block_reason=(
                "User registration method is not listed in "
                "PROTECT_USER_DETAILS_FOR_REGISTRATION_METHODS, so the user's "
                "organization claim is not trusted for autoprovisioning."
            ),
            lookup_performed=True,
        )

    if not user.organization:
        return CustomerResolution(
            None,
            block_reason="User has no organization claim from the identity provider.",
            lookup_performed=True,
        )

    candidates = list(Customer.objects.filter(name=user.organization))
    if not candidates:
        return CustomerResolution(
            None,
            block_reason=f"No organization found with name='{user.organization}'.",
            lookup_performed=True,
        )
    if len(candidates) > 1:
        return CustomerResolution(
            None,
            block_reason=(
                f"Multiple organizations ({len(candidates)}) share "
                f"name='{user.organization}'; cannot resolve unambiguously."
            ),
            candidates=tuple(candidates),
            ambiguous=True,
            lookup_performed=True,
        )
    return CustomerResolution(
        candidates[0], candidates=tuple(candidates), lookup_performed=True
    )


PROJECT_NAME_LIMIT = cast(int, cast(Field, Project._meta.get_field("name")).max_length)


def get_resolved_name(rule: Rule, user: User) -> str:
    """The name ``rule`` resolves for ``user``, as ``ProvisionedProject`` stores it."""
    return rule.resolve_project_name(user)[:PROJECT_NAME_LIMIT]


def _find_own_project(rule: Rule, user: User, customer: Customer) -> Project | None:
    """The project created for ``user`` by ``rule``, or by another rule under the
    name ``rule`` resolves."""
    removals = UserRole.objects.filter(
        user=user,
        content_type=ContentType.objects.get_for_model(Project),
        source__startswith=GRANT_SOURCE_PREFIX,
        is_active=False,
    ).exclude(revoke_reason__startswith=REVOKE_REASON_PREFIX)
    records = (
        ProvisionedProject.objects.filter(
            user=user, project__customer=customer, project__is_removed=False
        )
        .filter(Q(rule=rule) | Q(resolved_name=get_resolved_name(rule, user)))
        .select_related("project")
    )
    # The rule's own project first.
    for record in sorted(records, key=lambda record: record.rule_id != rule.id):
        if record.project.name == record.project_name:
            return record.project
        # It was renamed, maybe because it was handed to others. It stays the
        # user's unless a person has taken a role from them that a rule gave.
        if not removals.filter(object_id=record.project_id).exists():
            return record.project
    return None


def find_project(
    rule: Rule, user: User, customer: Customer
) -> tuple[Project | None, str]:
    """The project ``rule`` leads ``user`` to, or None and the name to give it.

    A name that is the same for every user leads all of them to one project. Any
    other depends on the user, who may have chosen it to match a project of
    others, so it only leads to one created for them, or to one of that name
    where they already hold the role the rule grants.
    """
    name = rule.resolve_project_name(user)
    available = Project.available_objects.filter(customer=customer).order_by("pk")
    if not rule.names_projects_by_user:
        return available.filter(name=name).first(), name

    project = _find_own_project(rule, user, customer)
    if project is None:
        project = available.filter(
            name=name,
            id__in=UserRole.objects.filter(
                user=user,
                content_type=ContentType.objects.get_for_model(Project),
                role=rule.project_role or ProjectRole.ADMIN,
                is_active=True,
            ).values("object_id"),
        ).first()
    if project is not None:
        return project, project.name

    return None, next(
        candidate
        for candidate in distinct_project_names(name, user.username, PROJECT_NAME_LIMIT)
        if not available.filter(name=candidate).exists()
    )


# A project and the role in it are created together.
SAME_TIME = datetime.timedelta(minutes=1)


def _provisioned_before_sources(rule: Rule, user: User, customer: Customer) -> bool:
    """Did ``rule`` seem to provision ``user`` before rules left their ``source``
    on a role?

    The name no longer tells: the user or the project may have been renamed
    since. What is left is the role of the rule, granted by nobody, and the
    user's order of the rule's plan in the same project. A project created
    for the user also got the role together with it, and before anyone else.
    That is enough not to provision the user once more, but not to give any
    access to the project.
    """
    if not rule.plan and not rule.names_projects_by_user:
        # To join the shared project is all there is to do, and nothing is ordered.
        return False
    grants = UserRole.objects.filter(
        content_type=ContentType.objects.get_for_model(Project)
    )
    created = dict(
        grants.filter(
            user=user,
            role=rule.project_role or ProjectRole.ADMIN,
            source="",
            created_by=None,
            created__gte=rule.created,
        )
        .order_by("-created")
        .values_list("object_id", "created")
    )
    if not created:
        return False
    # Since the first role with a source, the rules have left it on every role.
    first_sourced = (
        UserRole.objects.filter(source__startswith=GRANT_SOURCE_PREFIX)
        .order_by("created")
        .values_list("created", flat=True)
        .first()
    )
    if first_sourced is not None:
        created = {pk: time for pk, time in created.items() if time < first_sourced}

    # An awarded project gets its roles the same way.
    projects = Project.objects.filter(id__in=created, proposal=None)
    if rule.plan:
        # Wherever the project is by now: it may have moved.
        projects = projects.filter(
            id__in=Order.objects.filter(created_by=user, plan=rule.plan).values(
                "project_id"
            )
        )
    else:
        projects = projects.filter(customer=customer)
    names_of_others = {
        other.resolve_project_name(user)
        for other in Rule.objects.filter(create_project=True).exclude(pk=rule.pk)
    }
    projects = projects.exclude(name__in=names_of_others)
    if rule.names_projects_by_user:
        projects = [
            project
            for project in projects
            if abs(created[project.pk] - project.created) < SAME_TIME
            and not grants.filter(
                object_id=project.pk, created__lt=created[project.pk]
            ).exists()
        ]
    for project in projects:
        logger.info(
            "Auto-provisioning rule '%s' provisions nothing for user %s, who seems "
            "to have got project %s from it before.",
            rule.name,
            user.uuid.hex,
            project.uuid.hex,
        )
        return True
    return False


def has_provisioned_project(rule: Rule, user: User, customer: Customer) -> bool:
    """Has ``rule`` already provisioned its project for ``user``?

    A rule creates its project once per user. Any of these counts as proof,
    deleted projects included, and whether a role is still active or has been
    revoked:

    - a project role granted under the rule's own ``grant_source``. This still
      holds after the project is renamed or deleted, because deleting a project
      revokes its role rows rather than removing them;
    - a project recorded as created by the rule for the user;
    - any role the user has held on a project created for them under the name
      the rule resolves, or having that name in ``customer``. Grants made before
      ``source`` existed are empty, so without this check those users would get
      a deleted project back on their next login;
    - what the rule left before ``source`` existed, whatever the name of the
      project is by now (see ``_provisioned_before_sources``).
    """
    held = UserRole.objects.filter(
        user=user, content_type=ContentType.objects.get_for_model(Project)
    )
    if held.filter(source=rule.grant_source).exists():
        return True
    name = rule.resolve_project_name(user)
    records = ProvisionedProject.objects.filter(user=user)
    # Wherever the project is by now: it may have moved to another organization.
    if records.filter(rule=rule).exists():
        return True
    # objects, not available_objects: a soft-deleted project still counts.
    project_ids = Project.objects.filter(
        Q(name=name)
        | Q(
            id__in=records.filter(resolved_name=get_resolved_name(rule, user)).values(
                "project_id"
            )
        ),
        customer=customer,
    ).values("id")
    if held.filter(object_id__in=project_ids).exists():
        return True
    return _provisioned_before_sources(rule, user, customer)


def _scope_key(scope, role_id: int) -> tuple[int, int, int]:
    content_type = ContentType.objects.get_for_model(type(scope))
    return (content_type.id, scope.id, role_id)


def get_asserted_grants(user: User, rules=None) -> dict:
    """The ``(scope, role)`` pairs the currently-matching rules assert for a user.

    Projects are only *considered*, never created: creation (and the marketplace
    order that may accompany it) stays in the provisioning handler, which runs
    once when the account appears. Reconciliation runs on every login and must
    stay side-effect free apart from the role writes themselves.
    """
    if rules is None:
        rules = Rule.objects.all()

    asserted: dict[tuple[int, int, int], tuple] = {}
    for rule in rules:
        if not Rule.evaluate_for_user(rule, user).matched:
            continue
        resolution = resolve_customer(rule, user)
        customer = resolution.customer
        if customer is None:
            logger.debug(
                "Auto-provisioning rule '%s' matches user %s but resolves no "
                "organization: %s",
                rule.name,
                user.username,
                resolution.block_reason,
            )
            continue

        if rule.customer_role_id:
            asserted[_scope_key(customer, rule.customer_role_id)] = (
                customer,
                rule.customer_role,
                rule,
            )

        if rule.create_project:
            # The API requires a project role, but rules created by fixtures or
            # by hand may omit it; ADMIN has always been the implicit default.
            project_role = rule.project_role or ProjectRole.ADMIN
            project, _ = find_project(rule, user, customer)
            if project is not None:
                asserted[_scope_key(project, project_role.id)] = (
                    project,
                    project_role,
                    rule,
                )

    return asserted


def reconcile_autoprovisioned_roles(user: User, dry_run: bool = False) -> dict:
    """Bring a user's rule-issued roles in line with what the rules now assert.

    Returns ``{"granted": [...], "revoked": [...]}`` of human-readable labels,
    for the management command and for tests.
    """
    rules = list(
        Rule.objects.select_related("customer", "customer_role", "project_role")
    )
    if not rules:
        return {"granted": [], "revoked": []}

    asserted = get_asserted_grants(user, rules)
    granted: list[str] = []
    revoked: list[str] = []

    existing = {
        (role.content_type_id, role.object_id, role.role_id): role
        for role in UserRole.objects.filter(user=user, is_active=True)
    }
    # Grants this rule set has issued before and later revoked. A user who
    # regains a claim gets the same row back rather than a second one:
    # ``(user, scope, role)`` is treated as unique while active elsewhere in the
    # codebase (``validate_role_grant`` refuses a duplicate), and User follows
    # the same reactivate-in-place convention when it regains a role.
    revoked_by_us = {}
    sources = {rule.grant_source for rule in rules}
    for row in UserRole.objects.filter(
        user=user, is_active=False, source__in=sources
    ).order_by("created"):
        # Latest wins for rows predating this behaviour.
        revoked_by_us[(row.content_type_id, row.object_id, row.role_id)] = row

    for key, (scope, role, rule) in asserted.items():
        if key in existing:
            continue
        label = f"{role.name} on {scope}"
        if dry_run:
            granted.append(label)
            continue

        reason = GRANT_REASON.format(name=rule.name)
        previous = revoked_by_us.get(key)
        if previous is not None and previous.source == rule.grant_source:
            # restore() does not re-check the org-scoping policy, so do it here:
            # the role may have been concealed for this organization since the
            # grant was made, and coming back must not smuggle it past that.
            try:
                check_grant_policy(scope, role)
            except ValidationError as exc:
                logger.warning(
                    "Skipped restoring role %s for user %s on %s: %s",
                    role,
                    user.uuid.hex,
                    scope,
                    exc,
                )
                continue
            previous.restore(reason=reason, grant_reason=reason)
            granted.append(label)
            continue

        # add_user_or_skip, not add_user: a role concealed for this organization
        # or unavailable for the scope is skipped and logged, so one rejected
        # grant does not abort the rest of the reconciliation.
        user_role = scope.add_user_or_skip(
            user,
            role,
            source=rule.grant_source,
            reason=reason,
        )
        if user_role is not None:
            granted.append(label)

    # Only rules that opted in may revoke, and only rows they themselves issued:
    # a grant made by a person carries source="" and is never a candidate.
    revocable = {
        rule.grant_source: rule for rule in rules if rule.revoke_when_unmatched
    }
    if revocable:
        stale = UserRole.objects.filter(
            user=user, is_active=True, source__in=revocable.keys()
        ).select_related("role")
        for user_role in stale:
            key = (user_role.content_type_id, user_role.object_id, user_role.role_id)
            if key in asserted:
                continue
            revoked.append(f"{user_role.role.name} on {user_role.scope}")
            if not dry_run:
                # Name the rule in the audit event: "a system revoked this" is
                # not an answer anyone can act on.
                user_role.revoke(
                    reason=REVOKE_REASON.format(name=revocable[user_role.source].name)
                )

    if (granted or revoked) and not dry_run:
        logger.info(
            "Auto-provisioning reconciliation for user %s: granted %s, revoked %s.",
            user.username,
            granted or "nothing",
            revoked or "nothing",
        )
    return {"granted": granted, "revoked": revoked}
