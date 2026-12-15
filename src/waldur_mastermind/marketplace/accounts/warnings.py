"""What a service provider should know about an offering's accounts.

A member can be left without access in ways nothing in Waldur shows: an account
that was never created, one in OK without a username (the site agent skips it),
one stuck in a state nobody moves it out of. This module names those cases so
the provider sees them next to the accounts.

Two kinds of warning:

* **Account warnings** are facts about one offering user. Each is a database
  condition (:func:`account_conditions`), so the offering users list carries
  them as annotations in the same query and filters on the same rule.
* **Offering warnings** are about accounts that do not exist (expected but
  missing), accounts the provider cannot see, the offering's setup and its
  resources. :func:`offering_warnings` computes them for one offering.

"Stuck" warnings read the account's ``modified`` time: there is no state-change
timestamp, so any save resets the clock. That errs towards warning later, not
towards false alarms.
"""

import datetime
from collections import defaultdict
from dataclasses import dataclass

from django.contrib.contenttypes.models import ContentType
from django.db.models import (
    BooleanField,
    Case,
    Count,
    Exists,
    F,
    OuterRef,
    Q,
    Value,
    When,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core.models import User
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_scope_ids, has_permission
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.accounts.options import OfferingUserPluginOptions
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.plugin_options import AccountPluginOptions
from waldur_mastermind.marketplace.enums import (
    OFFERING_USER_ALLOWED_OFFERING_TYPES,
    SITE_AGENT_OFFERING,
    AccountScopes,
    OfferingStates,
    OfferingUserStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix import models as posix_models
from waldur_mastermind.marketplace.posix.options import GLAuthPluginOptions
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.utils import UsernameGenerationPolicy


class AccountWarnings:
    """Codes of the warnings about one offering user."""

    NO_USERNAME = "no_username"
    STUCK_CREATING = "stuck_creating"
    STUCK_VALIDATION = "stuck_validation"
    STUCK_DELETING = "stuck_deleting"
    ERROR = "error"
    ERROR_WITHOUT_REASON = "error_without_reason"
    WITHOUT_ACCESS = "without_access"
    RESTRICTED = "restricted"
    USERNAME_CONFLICT = "username_conflict"
    NOT_PROVIDER_BACKED = "not_provider_backed"
    MISSING_POSIX_IDS = "missing_posix_ids"

    CHOICES = (
        (NO_USERNAME, _("In OK state without a username")),
        (STUCK_CREATING, _("Waiting to be created for too long")),
        (STUCK_VALIDATION, _("Waiting for account linking or validation for too long")),
        (STUCK_DELETING, _("Waiting to be deleted for too long")),
        (ERROR, _("Creation or deletion failed")),
        (ERROR_WITHOUT_REASON, _("Failed without a reason")),
        (WITHOUT_ACCESS, _("Holds an account but no longer has access")),
        (RESTRICTED, _("Restricted")),
        (USERNAME_CONFLICT, _("Username also used by another person")),
        (NOT_PROVIDER_BACKED, _("Not backed by a provider account")),
        (MISSING_POSIX_IDS, _("Missing a UID or primary GID")),
    )

    VALUES = [code for code, _label in CHOICES]


class MissingAccountKinds:
    """Why an expected account does not exist."""

    MISSING = "missing"
    WAITING_FOR_CONSENT = "waiting_for_consent"


class OfferingLevelWarnings:
    USERNAMES_NOT_GENERATED = "usernames_not_generated"
    USERNAMES_DISABLED = "usernames_disabled"
    AGENT_DISCONNECTED = "agent_disconnected"


class ResourceWarnings:
    NO_BACKEND_ID = "no_backend_id"
    MEMBER_ACCESS_RESTRICTED = "member_access_restricted"
    NOT_SYNCED = "not_synced"


ERROR_STATES = (OfferingUserStates.ERROR_CREATING, OfferingUserStates.ERROR_DELETING)

ANNOTATION_PREFIX = "_warning_"


def stuck_after() -> datetime.timedelta:
    return datetime.timedelta(hours=config.OFFERING_USER_STUCK_AFTER_HOURS)


@dataclass(frozen=True)
class _OfferingFacts:
    """Per-offering settings that decide some warnings, resolved in Python.

    Account scope and POSIX pools follow the offering-then-provider rule of
    ``resolve_account_setting`` and ``PosixIdPool.resolve``, which is not a
    database condition. They are resolved here for every offering at once, in
    a fixed number of queries, and the conditions filter on the ids.
    """

    provider_scoped: frozenset
    expects_uid: frozenset
    expects_gid: frozenset


def _expected_namespaces(offering, pool) -> set:
    """POSIX ids the offering's accounts should carry."""
    if not GLAuthPluginOptions.of(offering).enable_posix_account:
        return set()
    from_pool = posix_ids.pool_sourced_namespaces(offering)
    expected = set()
    for namespace in (posix_ids.UID, posix_ids.GID):
        if namespace in from_pool:
            # Without a pool covering it the offering assigns no such id, by
            # design; that is not a fault of the account.
            if pool is not None and pool.manages(namespace):
                expected.add(namespace)
        else:
            # Taken from the Waldur user (an identity claim).
            expected.add(namespace)
    return expected


def _offering_facts(offering_ids) -> _OfferingFacts:
    # Every offering of the providers involved, not only the given ones: an
    # account clashes with one in a sibling offering sharing the directory.
    offerings = list(
        catalog_models.Offering.objects.filter(
            customer_id__in=catalog_models.Offering.objects.filter(
                id__in=offering_ids
            ).values("customer_id")
        ).select_related("customer__serviceprovider")
    )
    offering_pools = {}
    for pool in posix_models.PosixIdPool.objects.filter(
        offering_id__in=[offering.id for offering in offerings]
    ):
        offering_pools.setdefault(pool.offering_id, pool)
    provider_pools = {}
    for pool in posix_models.PosixIdPool.objects.filter(
        service_provider__customer_id__in={o.customer_id for o in offerings}
    ).select_related("service_provider"):
        provider_pools.setdefault(pool.service_provider.customer_id, pool)

    provider_scoped, expects_uid, expects_gid = set(), set(), set()
    for offering in offerings:
        if offering.resolve_account_scope() == AccountScopes.PROVIDER:
            provider_scoped.add(offering.id)
        pool = offering_pools.get(offering.id) or provider_pools.get(
            offering.customer_id
        )
        namespaces = _expected_namespaces(offering, pool)
        if posix_ids.UID in namespaces:
            expects_uid.add(offering.id)
        if posix_ids.GID in namespaces:
            expects_gid.add(offering.id)
    return _OfferingFacts(
        frozenset(provider_scoped), frozenset(expects_uid), frozenset(expects_gid)
    )


def _has_access():
    """The account's user holds a role on a project with a live resource of the
    offering: the rule ``request_offering_user_deletion_for_user`` applies."""
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    return Exists(
        resources_models.Resource.objects.filter(
            offering_id=OuterRef("offering_id"),
            project_id__in=UserRole.objects.filter(
                is_active=True,
                content_type=project_ct,
                user_id=OuterRef(OuterRef("user_id")),
            ).values("object_id"),
        ).exclude(state=ResourceStates.TERMINATED)
    )


def _empty(field):
    return Q(**{f"{field}__isnull": True}) | Q(**{field: ""})


def _missing_metadata(key):
    return ~Q(backend_metadata__has_key=key) | Q(
        **{f"backend_metadata__{key}__isnull": True}
    )


def account_conditions(offering_ids) -> dict:
    """The database condition of every account warning, by code.

    ``offering_ids``: the offerings whose accounts are being checked (a list
    or a values queryset), for the settings resolved per offering.
    """
    facts = _offering_facts(offering_ids)
    cutoff = timezone.now() - stuck_after()
    live = Q(state__in=OfferingUserStates.LIVE_STATES)
    error = Q(state__in=ERROR_STATES)

    other_live_accounts = accounts_models.OfferingUser.objects.filter(
        state__in=OfferingUserStates.LIVE_STATES,
        username=OuterRef("username"),
    ).exclude(user_id=OuterRef("user_id"))
    # Two people with one username clash inside an offering, and across a
    # provider's offerings when both share the provider's directory.
    same_offering = Exists(
        other_live_accounts.filter(offering_id=OuterRef("offering_id"))
    )
    same_provider_directory = Exists(
        other_live_accounts.filter(
            offering__customer_id=OuterRef("offering__customer_id"),
            offering_id__in=facts.provider_scoped,
        )
    )

    return {
        AccountWarnings.NO_USERNAME: Q(state=OfferingUserStates.OK)
        & _empty("username"),
        AccountWarnings.STUCK_CREATING: Q(
            state__in=(
                OfferingUserStates.CREATION_REQUESTED,
                OfferingUserStates.CREATING,
            ),
            modified__lt=cutoff,
        ),
        AccountWarnings.STUCK_VALIDATION: Q(
            state__in=(
                OfferingUserStates.PENDING_ACCOUNT_LINKING,
                OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
            ),
            modified__lt=cutoff,
        ),
        AccountWarnings.STUCK_DELETING: Q(
            state__in=(
                OfferingUserStates.DELETION_REQUESTED,
                OfferingUserStates.DELETING,
            ),
            modified__lt=cutoff,
        ),
        AccountWarnings.ERROR: error,
        AccountWarnings.ERROR_WITHOUT_REASON: error & Q(service_provider_comment=""),
        AccountWarnings.WITHOUT_ACCESS: live
        & (Q(user__is_active=False) | ~_has_access()),
        AccountWarnings.RESTRICTED: Q(is_restricted=True)
        & ~Q(state=OfferingUserStates.DELETED),
        AccountWarnings.USERNAME_CONFLICT: live
        & ~_empty("username")
        & (
            same_offering
            | (Q(offering_id__in=facts.provider_scoped) & same_provider_directory)
        ),
        AccountWarnings.NOT_PROVIDER_BACKED: Q(
            offering_id__in=facts.provider_scoped,
            service_provider_account__isnull=True,
        )
        & ~Q(state=OfferingUserStates.DELETED),
        AccountWarnings.MISSING_POSIX_IDS: live
        & (
            (Q(offering_id__in=facts.expects_uid) & _missing_metadata("uidnumber"))
            | (Q(offering_id__in=facts.expects_gid) & _missing_metadata("primarygroup"))
        ),
    }


def annotate_account_warnings(queryset):
    """Mark each row with every account warning, in the same query."""
    conditions = account_conditions(queryset.values("offering_id").distinct())
    return queryset.annotate(
        **{
            f"{ANNOTATION_PREFIX}{code}": Case(
                When(condition, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            )
            for code, condition in conditions.items()
        }
    )


def filter_by_account_warnings(queryset, codes, request):
    """Accounts with any of the given warnings, among those whose warnings the
    caller may see: a filter must not tell what the field hides."""
    conditions = account_conditions(queryset.values("offering_id").distinct())
    matching = Q(pk__in=[])
    for code in codes:
        matching |= conditions[code]
    return queryset.filter(matching).filter(_visible_offerings(request))


# Who sees the warnings: who can do something about them. Fixing an account
# (its username, its state) takes UPDATE_OFFERING_USER, so that permission is
# the rule, whichever roles a deployment grants it to; staff and support see
# everything, as they do the accounts themselves.
WARNINGS_PERMISSION = PermissionEnum.UPDATE_OFFERING_USER
WARNINGS_ACCESS = access.any_of(
    access.staff_or_support(),
    access.permission(WARNINGS_PERMISSION, ["*", "customer"]),
)


def _visible_offerings(request) -> Q:
    """Accounts of the offerings whose warnings the caller sees, as a condition."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated or not user.is_active:
        return Q(pk__in=[])
    if user.is_staff or user.is_support:
        return Q()
    return Q(
        offering_id__in=get_scope_ids(
            user,
            ContentType.objects.get_for_model(catalog_models.Offering),
            permission=WARNINGS_PERMISSION,
        )
    ) | Q(
        offering__customer_id__in=get_scope_ids(
            user,
            ContentType.objects.get_for_model(structure_models.Customer),
            permission=WARNINGS_PERMISSION,
        )
    )


def sees_account_warnings(request, offering, cache: dict) -> bool:
    """Whether the caller sees the offering's account warnings (WARNINGS_ACCESS);
    the answer is kept in ``cache`` per offering."""
    user = getattr(request, "user", None)
    if user is None or not user.is_authenticated:
        return False
    if user.is_staff or user.is_support:
        return True
    if offering.id not in cache:
        cache[offering.id] = has_permission(
            request, WARNINGS_PERMISSION, offering
        ) or has_permission(request, WARNINGS_PERMISSION, offering.customer)
    return cache[offering.id]


@access.describes(WARNINGS_ACCESS, needs_object=True)
def can_see_offering_warnings(request, view, obj=None):
    if obj is not None and not sees_account_warnings(request, obj, {}):
        raise rf_exceptions.PermissionDenied()


def attach_account_warnings(offering_users) -> None:
    """Annotate already loaded accounts with one query over their own rows, so
    the facts are loaded for their offerings only, not for every offering the
    list could reach."""
    offering_users = list(offering_users)
    if not offering_users:
        return
    names = [f"{ANNOTATION_PREFIX}{code}" for code in AccountWarnings.VALUES]
    rows = annotate_account_warnings(
        accounts_models.OfferingUser.objects.filter(
            pk__in=[offering_user.pk for offering_user in offering_users]
        )
    ).values("pk", *names)
    flags = {row["pk"]: row for row in rows}
    for offering_user in offering_users:
        row = flags.get(offering_user.pk, {})
        for name in names:
            setattr(offering_user, name, row.get(name, False))


def account_warnings_of(offering_user) -> list:
    """The warning codes of an offering user annotated by
    :func:`attach_account_warnings`; computed with one query if it was not."""
    if not hasattr(offering_user, f"{ANNOTATION_PREFIX}{AccountWarnings.NO_USERNAME}"):
        annotated = annotate_account_warnings(
            accounts_models.OfferingUser.objects.filter(pk=offering_user.pk)
        ).first()
        if annotated is None:
            return []
        offering_user = annotated
    return [
        code
        for code in AccountWarnings.VALUES
        if getattr(offering_user, f"{ANNOTATION_PREFIX}{code}", False)
    ]


# Offering-level warnings


def _creates_accounts(offering) -> bool:
    """Whether Waldur creates this offering's accounts for its members: the
    periodic sync's and the role and resource event tasks' rule."""
    return (
        offering.type in OFFERING_USER_ALLOWED_OFFERING_TYPES
        and offering.state in (OfferingStates.ACTIVE, OfferingStates.PAUSED)
        and OfferingUserPluginOptions.of(
            offering
        ).service_provider_can_create_offering_user
    )


def _last_failures(offering, users) -> dict:
    """The latest account-creation failure recorded for each user, by user id.

    Read from :class:`AccountCreationFailure`, one row per account, rather than
    from the event log: events may be pruned, and finding the latest per member
    meant searching JSON context across every failure ever logged.
    """
    rows = accounts_models.AccountCreationFailure.objects.filter(
        offering=offering, user__in=users
    ).values("user_id", "reason", "last_failed_at")
    return {
        row["user_id"]: {"reason": row["reason"], "created": row["last_failed_at"]}
        for row in rows
    }


def _members_without_account(offering) -> dict:
    """Active members of projects with an OK resource of the offering who hold
    no account on it, or only a deleted one: ``{user id: {project id, ...}}``.

    Whether Waldur is expected to create those accounts is the caller's
    question: :func:`missing_accounts` asks it, the ``usernames_disabled``
    warning counts the members an offering cannot serve at all.
    """
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    project_ids = resources_models.Resource.objects.filter(
        offering=offering, state=ResourceStates.OK
    ).values("project_id")
    projects_of_user = defaultdict(set)
    for user_id, project_id in UserRole.objects.filter(
        is_active=True,
        user__is_active=True,
        content_type=project_ct,
        object_id__in=project_ids,
    ).values_list("user_id", "object_id"):
        projects_of_user[user_id].add(project_id)

    has_account = set(
        accounts_models.OfferingUser.objects.filter(
            offering=offering, user_id__in=list(projects_of_user)
        )
        .exclude(state=OfferingUserStates.DELETED)
        .values_list("user_id", flat=True)
    )
    return {
        user_id: projects
        for user_id, projects in projects_of_user.items()
        if user_id not in has_account
    }


def missing_accounts(offering) -> list:
    """Members expected to hold an account on the offering who do not.

    Expected means the rule of the periodic sync (``user_offerings_mapping``):
    an active member of a project with a resource of the offering in OK, on an
    active or paused offering of a type with offering users that lets Waldur
    create them. Unlike the sync this holds under the ``service_provider``
    username policy too, because the role and resource event tasks create the
    account then, waiting for its username.

    A member whose only obstacle is the offering's terms of service, when
    consent is enforced, is reported as waiting for consent instead.
    """
    if not _creates_accounts(offering):
        return []

    projects_of_user = _members_without_account(offering)
    missing_ids = list(projects_of_user)
    if not missing_ids:
        return []

    consented = None
    if config.ENFORCE_USER_CONSENT_FOR_OFFERINGS and offering.has_terms_of_service():
        consented = set(
            catalog_models.UserOfferingConsent.objects.filter(
                offering=offering,
                user_id__in=missing_ids,
                revocation_date__isnull=True,
            ).values_list("user_id", flat=True)
        )

    users = list(User.objects.filter(id__in=missing_ids).order_by("username"))
    projects = {
        project.id: project
        for project in structure_models.Project.objects.filter(
            id__in={pid for uid in missing_ids for pid in projects_of_user[uid]}
        )
    }
    failures = _last_failures(offering, users)

    result = []
    for user in users:
        kind = (
            MissingAccountKinds.WAITING_FOR_CONSENT
            if consented is not None and user.id not in consented
            else MissingAccountKinds.MISSING
        )
        result.append(
            {
                "kind": kind,
                "user": user,
                "projects": sorted(
                    (
                        projects[pid]
                        for pid in projects_of_user[user.id]
                        if pid in projects
                    ),
                    key=lambda project: project.name,
                ),
                "last_failure": failures.get(user.id),
            }
        )
    return result


def _offering_level_warnings(offering) -> list:
    warnings = []
    policy = offering.resolve_account_setting(
        "username_generation_policy", UsernameGenerationPolicy.SERVICE_PROVIDER.value
    )
    provider_names_accounts = policy == UsernameGenerationPolicy.SERVICE_PROVIDER.value
    if provider_names_accounts:
        # A new account waits for its username until the agent's next run, so
        # only one that has waited past the threshold is worth a warning.
        waiting = (
            accounts_models.OfferingUser.objects.filter(
                offering=offering,
                state__in=(
                    OfferingUserStates.CREATION_REQUESTED,
                    OfferingUserStates.CREATING,
                ),
                modified__lt=timezone.now() - stuck_after(),
            )
            .filter(_empty("username"))
            .count()
        )
        if waiting:
            warnings.append(
                {
                    "code": OfferingLevelWarnings.USERNAMES_NOT_GENERATED,
                    "count": waiting,
                }
            )
    if (
        # As the site agent reads it: the offering's own option, not the
        # inherited default. An offering that never set up accounts (storage
        # with no logins, say) leaves it unset, and the agent syncs it as usual.
        AccountPluginOptions.of(offering).username_generation_policy
        == UsernameGenerationPolicy.SERVICE_PROVIDER
        and offering.type == SITE_AGENT_OFFERING
        # Like missing accounts: a draft or archived offering serves nobody.
        and offering.state in (OfferingStates.ACTIVE, OfferingStates.PAUSED)
        and not OfferingUserPluginOptions.of(
            offering
        ).service_provider_can_create_offering_user
    ):
        # The site agent refuses this combination: it logs an ERROR, generates
        # no usernames and skips membership sync, while Waldur creates no
        # accounts either. Reported even before the first member arrives,
        # because the setup itself is what is wrong.
        warnings.append(
            {
                "code": OfferingLevelWarnings.USERNAMES_DISABLED,
                "count": len(_members_without_account(offering)),
            }
        )
    disconnected = marketplace_hooks.count_disconnected_site_agents(offering)
    if disconnected:
        warnings.append(
            {"code": OfferingLevelWarnings.AGENT_DISCONNECTED, "count": disconnected}
        )
    return warnings


# ``last_sync`` starts at the resource's creation time and moves only when the
# site agent's membership sync finishes a resource; usage reporting never moves
# it. A resource synced at least once is one whose ``last_sync`` has left its
# creation time behind.
_SYNCED_MARGIN = datetime.timedelta(minutes=1)


def _membership_synced(offering) -> bool:
    """Whether the site agent has ever run membership sync on the offering.

    An offering whose agent only reports usage keeps every ``last_sync`` at its
    creation time, so without this every resource would read as not synced.
    """
    return resources_models.Resource.objects.filter(
        offering=offering,
        state__in=(ResourceStates.OK, ResourceStates.ERRED),
        last_sync__gt=F("created") + _SYNCED_MARGIN,
    ).exists()


def resource_warnings(offering) -> list:
    """OK and ERRED resources whose members the site agent does not sync."""
    is_site_agent = offering.type == SITE_AGENT_OFFERING
    checks_sync = is_site_agent and _membership_synced(offering)
    cutoff = timezone.now() - stuck_after()
    condition = Q(restrict_member_access=True)
    if is_site_agent:
        condition |= Q(backend_id="")
    if checks_sync:
        condition |= Q(last_sync__lt=cutoff)
    resources = (
        resources_models.Resource.objects.filter(
            offering=offering,
            state__in=(ResourceStates.OK, ResourceStates.ERRED),
        )
        .filter(condition)
        .select_related("project")
        .order_by("name")
    )
    result = []
    for resource in resources:
        codes = []
        if is_site_agent and not resource.backend_id:
            codes.append(ResourceWarnings.NO_BACKEND_ID)
        if resource.restrict_member_access:
            codes.append(ResourceWarnings.MEMBER_ACCESS_RESTRICTED)
        if checks_sync and resource.last_sync < cutoff:
            codes.append(ResourceWarnings.NOT_SYNCED)
        result.append({"resource": resource, "codes": codes})
    return result


def hidden_incomplete_profile_count(offering) -> int:
    """Accounts that providers do not see, because profile completeness is
    enforced and their user's profile lacks an attribute the offering exposes."""
    if not config.ENFORCE_OFFERING_USER_PROFILE_COMPLETENESS:
        return 0
    return (
        accounts_models.OfferingUser.objects.filter(offering=offering)
        .exclude(state=OfferingUserStates.DELETED)
        .filter(accounts_utils.build_incomplete_profile_q())
        .distinct()
        .count()
    )


def account_warning_counts(offering, accounts) -> dict:
    """How many of the offering's accounts carry each account warning.

    ``accounts``: the accounts the caller sees in the list, so that a count
    matches the rows its filter shows and tells nothing of an account the list
    hides (one whose user has not consented, say).
    """
    conditions = account_conditions([offering.id])
    # By id: the visible accounts come DISTINCT, and the conditional counts
    # over a DISTINCT queryset come out as zero.
    return accounts_models.OfferingUser.objects.filter(
        offering=offering, pk__in=accounts.values("pk")
    ).aggregate(
        **{
            code: Count("pk", filter=condition, distinct=True)
            for code, condition in conditions.items()
        }
    )


def offering_warnings(offering, accounts) -> dict:
    """Everything a provider should know about the offering's accounts;
    ``accounts`` are those the caller sees (see account_warning_counts)."""
    return {
        "account_warnings": account_warning_counts(offering, accounts),
        "missing_accounts": missing_accounts(offering),
        "hidden_incomplete_profile": hidden_incomplete_profile_count(offering),
        "offering_warnings": _offering_level_warnings(offering),
        "resources": resource_warnings(offering),
    }
