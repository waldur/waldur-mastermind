"""Who is in a feedback collector's or survey's audience.

A user is in the audience when any of its rules matches; a rule matches when
every condition set on it matches. No rules matches nobody.
"""

from dataclasses import dataclass, field

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.core import models as core_models
from waldur_core.core.validators import matches_access_email_pattern
from waldur_core.permissions import models as permissions_models
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.models import Offering, Resource

from . import models

UserKinds = models.FeedbackAudienceRule.UserKinds

# The mixin's filter names, as evaluate_for_user reports them, against the
# rule field each one reads.
MIXIN_CONDITIONS = {
    "affiliations": "user_affiliations",
    "email_patterns": "user_email_patterns",
    "identity_sources": "user_identity_sources",
    "nationalities": "user_nationalities",
    "organization_types": "user_organization_types",
    "assurance_levels": "user_assurance_levels",
    "claims": "user_claims",
}


@dataclass
class ConditionResult:
    condition: str
    matched: bool
    reason: str


@dataclass
class RuleResult:
    rule_uuid: str
    matched: bool
    conditions: list[ConditionResult] = field(default_factory=list)
    # The user's organisations this rule puts them in through, when the rule
    # names organisations or offerings; otherwise all of them count.
    customer_ids: set[int] = field(default_factory=set)
    narrowed: bool = False


def get_user_kind(user) -> str:
    if user.is_staff:
        return UserKinds.STAFF
    if user.is_support:
        return UserKinds.SUPPORT
    return UserKinds.REGULAR


def get_user_customer_ids(user) -> set[int]:
    """Organisations the user holds a role in, directly or through a project."""
    from waldur_core.structure.managers import (
        get_connected_customers,
        get_connected_projects,
    )

    project_customer_ids = structure_models.Project.available_objects.filter(
        id__in=get_connected_projects(user)
    ).values_list("customer_id", flat=True)
    return set(get_connected_customers(user)) | set(project_customer_ids)


def has_conditions(rule) -> bool:
    """Whether the rule sets anything at all; one that does not is refused."""
    return bool(
        rule.user_kinds
        or rule.user_affiliations
        or rule.user_email_patterns
        or rule.user_identity_sources
        or rule.user_nationalities
        or rule.user_organization_types
        or rule.user_assurance_levels
        or rule.user_claims
        or rule.roles.exists()
        or rule.customers.exists()
        or rule.offerings.exists()
        or rule.users.exists()
    )


def _role_scope_filter(customer_ids):
    """UserRole rows held within the given organisations: on them, their
    projects or their offerings."""
    customer_type = ContentType.objects.get_for_model(structure_models.Customer)
    project_type = ContentType.objects.get_for_model(structure_models.Project)
    offering_type = ContentType.objects.get_for_model(Offering)
    return (
        Q(content_type=customer_type, object_id__in=customer_ids)
        | Q(
            content_type=project_type,
            object_id__in=structure_models.Project.available_objects.filter(
                customer_id__in=customer_ids
            ).values("id"),
        )
        | Q(
            content_type=offering_type,
            object_id__in=Offering.objects.filter(customer_id__in=customer_ids).values(
                "id"
            ),
        )
    )


def _consumer_customer_ids(offerings, customer_ids) -> set[int]:
    """Of the given organisations, those using one of the offerings."""
    offering_ids = [offering.id for offering in offerings]
    return set(
        Resource.objects.filter(
            Q(offering_id__in=offering_ids) | Q(offering__parent_id__in=offering_ids),
            project__customer_id__in=customer_ids,
        )
        .exclude(state=ResourceStates.TERMINATED)
        .values_list("project__customer_id", flat=True)
    )


def evaluate_rule(rule, user, user_customer_ids=None) -> RuleResult:
    """Every condition the rule sets, with whether and why it matched."""
    conditions: list[ConditionResult] = []
    narrowed = False

    def add(name, matched, reason):
        conditions.append(ConditionResult(name, bool(matched), reason))

    if rule.user_kinds:
        kind = get_user_kind(user)
        add(
            "user_kinds",
            kind in rule.user_kinds,
            f"The user is {kind}",
        )

    users = list(rule.users.all())
    if users:
        listed = any(item.pk == user.pk for item in users)
        add("users", listed, "Listed" if listed else "Not in the list")

    customers = list(rule.customers.all())
    offerings = list(rule.offerings.all())
    # Looked up only when a condition needs it: the audience size checks
    # every candidate user one by one.
    if user_customer_ids is None and (customers or offerings):
        user_customer_ids = get_user_customer_ids(user)
    customer_ids = set(user_customer_ids or ())
    if customers:
        listed_ids = {customer.id for customer in customers}
        customer_ids &= listed_ids
        narrowed = True
        add(
            "customers",
            customer_ids,
            "Connected to "
            + ", ".join(sorted(c.name for c in customers if c.id in customer_ids))
            if customer_ids
            else "Not connected to any of these organisations",
        )

    if offerings:
        consumers = _consumer_customer_ids(offerings, customer_ids)
        customer_ids &= consumers
        narrowed = True
        add(
            "offerings",
            customer_ids,
            "An organisation of the user uses one of these offerings"
            if customer_ids
            else "No organisation of the user uses these offerings",
        )

    roles = list(rule.roles.all())
    if roles:
        grants = permissions_models.UserRole.objects.filter(
            user=user, is_active=True, role__in=roles
        )
        if customers:
            grants = grants.filter(
                _role_scope_filter([customer.id for customer in customers])
            )
        held = grants.select_related("role").first()
        add(
            "roles",
            held,
            f"Holds {held.role.name}"
            if held
            else (
                "Holds none of these roles in these organisations"
                if customers
                else "Holds none of these roles"
            ),
        )

    evaluation = core_models.UserDetailsMatchMixin.evaluate_for_user(rule, user)
    for result in evaluation.filter_results:
        if not result.configured or result.name not in MIXIN_CONDITIONS:
            continue
        if result.name == "email_patterns":
            # An authorization decision: the whole address must match, which
            # the mixin's own convenience match does not insist on.
            matched = matches_access_email_pattern(rule.user_email_patterns, user.email)
            reason = (
                "The email matches a pattern"
                if matched
                else "The email matches no pattern"
            )
            add("user_email_patterns", matched, reason)
        else:
            add(MIXIN_CONDITIONS[result.name], result.matched, result.reason)

    matched = bool(conditions) and all(item.matched for item in conditions)
    return RuleResult(
        rule_uuid=rule.uuid.hex,
        matched=matched,
        conditions=conditions,
        customer_ids=customer_ids if matched and narrowed else set(),
        narrowed=narrowed,
    )


def _rules(owner):
    return owner.audience_rules.prefetch_related(
        "roles", "customers", "offerings", "users"
    )


def check_user(owner, user) -> list[RuleResult]:
    """Per rule and condition, why the user is or is not in the audience."""
    customer_ids = get_user_customer_ids(user)
    return [evaluate_rule(rule, user, customer_ids) for rule in _rules(owner)]


def get_audience_customers(owner, user):
    """The organisations that put the user in the audience, or None if the
    user is outside it."""
    user_customer_ids = get_user_customer_ids(user)
    matched = [
        result
        for result in (
            evaluate_rule(rule, user, user_customer_ids) for rule in _rules(owner)
        )
        if result.matched
    ]
    if not matched:
        return None
    if any(not result.narrowed for result in matched):
        customer_ids = user_customer_ids
    else:
        customer_ids = set().union(*(result.customer_ids for result in matched))
    return structure_models.Customer.objects.filter(id__in=customer_ids)


def is_in_audience(owner, user) -> bool:
    return get_audience_customers(owner, user) is not None


def _connected_user_ids(customer_ids):
    """Users connected to the organisations, as get_user_customer_ids sees it."""
    customer_type = ContentType.objects.get_for_model(structure_models.Customer)
    project_type = ContentType.objects.get_for_model(structure_models.Project)
    return (
        permissions_models.UserRole.objects.filter(is_active=True)
        .filter(
            Q(content_type=customer_type, object_id__in=customer_ids)
            | Q(
                content_type=project_type,
                object_id__in=structure_models.Project.available_objects.filter(
                    customer_id__in=customer_ids
                ).values("id"),
            )
        )
        .values("user_id")
    )


def _candidate_users(rule):
    """Users who could match the rule, narrowed in the database by the
    conditions that can be; the rest are checked one by one."""
    users = core_models.User.objects.filter(is_active=True)
    kinds = set(rule.user_kinds or [])
    if kinds:
        kind_filter = Q()
        if UserKinds.STAFF in kinds:
            kind_filter |= Q(is_staff=True)
        if UserKinds.SUPPORT in kinds:
            kind_filter |= Q(is_support=True, is_staff=False)
        if UserKinds.REGULAR in kinds:
            kind_filter |= Q(is_staff=False, is_support=False)
        users = users.filter(kind_filter)
    listed = list(rule.users.values_list("id", flat=True))
    if listed:
        users = users.filter(id__in=listed)
    roles = list(rule.roles.values_list("id", flat=True))
    if roles:
        users = users.filter(
            id__in=permissions_models.UserRole.objects.filter(
                is_active=True, role_id__in=roles
            ).values("user_id")
        )
    customer_ids = list(rule.customers.values_list("id", flat=True))
    if customer_ids:
        users = users.filter(id__in=_connected_user_ids(customer_ids))
    offering_ids = list(rule.offerings.values_list("id", flat=True))
    if offering_ids:
        # Without this every active user would be checked one query at a time.
        consumers = (
            Resource.objects.filter(
                Q(offering_id__in=offering_ids)
                | Q(offering__parent_id__in=offering_ids)
            )
            .exclude(state=ResourceStates.TERMINATED)
            .values("project__customer_id")
        )
        users = users.filter(id__in=_connected_user_ids(consumers))
    if rule.user_identity_sources:
        users = users.filter(identity_source__in=rule.user_identity_sources)
    if rule.user_affiliations:
        any_affiliation = Q()
        for affiliation in rule.user_affiliations:
            any_affiliation |= Q(affiliations__contains=[affiliation])
        users = users.filter(any_affiliation)
    return users


def get_audience_size(owner) -> int:
    """How many active users are in the audience."""
    matched: set[int] = set()
    for rule in _rules(owner):
        # Skipped here rather than excluded in the query, which would grow
        # by one parameter per user already counted.
        for user in _candidate_users(rule).iterator():
            if user.id not in matched and evaluate_rule(rule, user).matched:
                matched.add(user.id)
    return len(matched)
