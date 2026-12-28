import logging
import re
import unicodedata
from collections import defaultdict

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import IntegrityError, InterfaceError, OperationalError, transaction
from django.db import models as models_module
from django.db.models import (
    F,
    Q,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import models as core_models
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    get_permissions,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure.managers import (
    get_connected_customers,
    get_connected_projects,
    get_customer_users,
    get_project_users,
)
from waldur_core.users import utils as users_utils
from waldur_mastermind.marketplace.accounts import models as accounts_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import role_scopes
from waldur_mastermind.marketplace.enums import (
    DELETION_FLOW_OFFERING_USER_STATES,
    OfferingUserStates,
    PosixIdSources,
    ResourceStates,
)
from waldur_mastermind.marketplace.posix import glauth as posix_glauth
from waldur_mastermind.marketplace.posix import ids as posix_ids
from waldur_mastermind.marketplace.posix.options import GLAuthPluginOptions
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings
from waldur_mastermind.marketplace.utils import UsernameGenerationPolicy

logger = logging.getLogger(__name__)


USERNAME_ANONYMIZED_POSTFIX_LENGTH = 5

# One default for the anonymized prefix, shared by the plugin-options serializer
# and the generator, so an offering saved through the API and one that never
# set the key produce the same names.
DEFAULT_ANONYMIZED_PREFIX = "waldur_"

USERNAME_POSTFIX_LENGTH = 2


def get_resource_role_user_ids(resource):
    """Ids of active users with an active role on ``resource`` itself or on
    one of its resource projects that has not been removed."""
    held_on = Q(pk__in=[])
    for scope in role_scopes.all_scopes():
        held_on |= Q(
            content_type=ContentType.objects.get_for_model(scope.model),
            object_id__in=scope.resource_object_ids(resource),
        )
    return UserRole.objects.filter(
        held_on,
        is_active=True,
        user__is_active=True,
    ).values_list("user_id", flat=True)


def get_resource_team_users(resource):
    """The resource's team: its project's users, plus users who hold a role
    only on the resource or on one of its resource projects."""
    return (
        core_models.User.objects.filter(
            Q(id__in=get_project_users(resource.project_id))
            | Q(id__in=get_resource_role_user_ids(resource))
        )
        .distinct()
        .order_by("username")
    )


def get_resource_users(resource):
    """Users who may work with ``resource``: its project's and organization's
    users, and users with a role on the resource or its resource projects."""
    return core_models.User.objects.filter(
        Q(id__in=get_project_users(resource.project_id))
        | Q(id__in=get_customer_users(resource.project.customer_id))
        | Q(id__in=get_resource_role_user_ids(resource))
    ).distinct()


def setup_linux_related_data(
    instance: accounts_models.OfferingUser
    | accounts_models.RobotAccount
    | accounts_models.ServiceProviderAccount,
    offering,
):
    posix_options = GLAuthPluginOptions.of(offering)
    if not posix_options.enable_posix_account:
        # Username-only offering: do not manage a POSIX/LDAP account.
        return

    # Fill the UID and the primary GID independently. Each is filled only when it
    # is actually missing, so a value already present in backend_metadata
    # (including a manual override) is never overwritten by filling the other.
    # A value is sourced either from the offering's pool (default) or, when the
    # offering's uid_source/gid_source is 'user_attribute', from the Waldur user's
    # uid_number/primary_gid (e.g. populated from an OIDC claim).
    sources = {
        posix_ids.UID: posix_options.uid_source,
        posix_ids.GID: posix_options.gid_source,
    }
    # Only OfferingUser is tied to a Waldur user; robot accounts always use the pool.
    user = getattr(instance, "user", None)
    for key, namespace, label, user_attr in (
        ("uidnumber", posix_ids.UID, "UID", "uid_number"),
        ("primarygroup", posix_ids.GID, "primary GID", "primary_gid"),
    ):
        if instance.backend_metadata.get(key):
            continue
        if sources[namespace] == PosixIdSources.USER_ATTRIBUTE:
            value = getattr(user, user_attr, None) if user is not None else None
            if value is None:
                logger.warning(
                    "%s source is the user attribute for offering %s, but %s %s "
                    "has no %s; left without a %s.",
                    label,
                    offering,
                    instance.__class__.__name__,
                    instance.pk,
                    user_attr,
                    label,
                )
                continue
            instance.backend_metadata[key] = value
            continue
        value = posix_ids.allocate(offering, namespace, instance)
        if value is None:
            # No POSIX ID pool covers this offering for this namespace — skip the
            # assignment. The account keeps its homedir/shell but stays out of
            # GLAuth for this identifier until a provider defines a pool.
            logger.warning(
                "No POSIX ID pool configured for offering %s; %s %s left without a %s.",
                offering,
                instance.__class__.__name__,
                instance.pk,
                label,
            )
            continue
        instance.backend_metadata[key] = value

    login_shell = instance.backend_metadata.get("loginShell")
    if not login_shell:
        instance.backend_metadata["loginShell"] = offering.resolve_account_setting(
            "login_shell", "/bin/bash"
        )

    if instance.username:
        # Derived from the username, so it is only meaningful once one exists —
        # an account materialised before its username is known keeps no homeDir
        # rather than a "/home/None" placeholder.
        homedir_prefix = offering.resolve_account_setting("homedir_prefix", "/home/")
        instance.backend_metadata["homeDir"] = f"{homedir_prefix}{instance.username}"


def sanitize_name(name):
    name = name.strip().lower()
    name = re.sub(r"\s+", "_", name)
    name = re.sub(r"\W+", "", name)
    name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return name


def resolve_posix_uid(user, offering, account=None) -> int | None:
    """The POSIX UID ``user`` holds (or is now given) on ``offering``, if any.

    Mirrors the UID half of :func:`setup_linux_related_data`: a value already
    recorded on ``account`` (including an operator's override) wins, then the
    user attribute when the offering sources UIDs from it, else the pool.
    ``posix_ids.allocate`` is idempotent and keyed on the Waldur user, so calling
    this before the account row exists hands out the same number the row later
    receives. Returns ``None`` when nothing resolves: POSIX accounts are off,
    no pool covers the offering, or the user carries no ``uid_number``.
    """
    if account is not None and (account.backend_metadata or {}).get("uidnumber"):
        return account.backend_metadata["uidnumber"]
    posix_options = GLAuthPluginOptions.of(offering)
    if not posix_options.enable_posix_account:
        return None
    if posix_options.uid_source == PosixIdSources.USER_ATTRIBUTE:
        return user.uid_number
    # The allocator only needs the principal behind the consumer, which for a
    # user account is the Waldur user -- so an unsaved row is enough to ask with.
    consumer = (
        account
        if account is not None
        else accounts_models.OfferingUser(offering=offering, user=user)
    )
    return posix_ids.allocate(offering, posix_ids.UID, consumer)


def _next_counter_username(offering, prefix):
    """Historical per-offering counter: the highest ``<prefix>NNNNN`` plus one."""
    previous_users = accounts_models.OfferingUser.objects.filter(
        offering=offering, username__istartswith=prefix
    ).order_by("username")

    last_user = previous_users.last()
    if last_user is not None and last_user.username:
        last_number = int(last_user.username[-USERNAME_ANONYMIZED_POSTFIX_LENGTH:])
        number = str(last_number + 1).zfill(USERNAME_ANONYMIZED_POSTFIX_LENGTH)
    else:
        number = "0".zfill(USERNAME_ANONYMIZED_POSTFIX_LENGTH)

    return f"{prefix}{number}"


def create_anonymized_username(user, offering, account=None):
    """``<prefix><uid>``: the name is a pure function of the user's POSIX identity.

    A counter scoped to one offering and a UID scoped to the provider disagree as
    soon as two offerings share a directory -- the same person gets two names for
    one UID, and two people can get one name. Deriving the name from the UID makes
    it unique wherever the UID is, stable for the person, and identical on every
    offering that draws from the same pool, so regenerating it is a no-op.

    Without a resolvable UID the per-offering counter is kept as a fallback, and
    the gap is logged rather than hidden.
    """
    prefix = offering.resolve_account_setting(
        "username_anonymized_prefix", DEFAULT_ANONYMIZED_PREFIX
    )
    uid = resolve_posix_uid(user, offering, account)
    if uid is not None:
        return f"{prefix}{uid}"
    logger.warning(
        "No POSIX UID resolves for user %s on offering %s; falling back to the "
        "per-offering counter for the anonymized username.",
        user,
        offering,
    )
    return _next_counter_username(offering, prefix)


def create_username_from_full_name(user, offering):
    first_name = sanitize_name(user.first_name)
    last_name = sanitize_name(user.last_name)

    username_raw = f"{first_name}_{last_name}"
    previous_users = accounts_models.OfferingUser.objects.filter(
        offering=offering, username__istartswith=username_raw
    ).order_by("username")

    last_user = previous_users.last()
    if last_user is not None and last_user.username:
        last_number = int(last_user.username[-USERNAME_POSTFIX_LENGTH:])
        number = str(last_number + 1).zfill(USERNAME_POSTFIX_LENGTH)
    else:
        number = "0".zfill(USERNAME_POSTFIX_LENGTH)

    return f"{username_raw}_{number}"


def create_username_from_freeipa_profile(user):
    return users_utils.get_external_profile_username(user)


def generate_username(user, offering, account=None):
    """The username ``user`` gets on ``offering`` under its generation policy.

    ``account`` is the row being named (an OfferingUser or the
    ServiceProviderAccount backing it) when one exists; the anonymized policy
    reads the POSIX identity already recorded on it.
    """
    username_generation_policy = offering.resolve_account_setting(
        "username_generation_policy", UsernameGenerationPolicy.SERVICE_PROVIDER
    )

    if username_generation_policy == UsernameGenerationPolicy.SERVICE_PROVIDER:
        return ""

    if username_generation_policy == UsernameGenerationPolicy.ANONYMIZED:
        return create_anonymized_username(user, offering, account)

    if username_generation_policy == UsernameGenerationPolicy.FULL_NAME:
        return create_username_from_full_name(user, offering)

    if username_generation_policy == UsernameGenerationPolicy.WALDUR_USERNAME:
        return user.username

    if username_generation_policy == UsernameGenerationPolicy.FREEIPA:
        return create_username_from_freeipa_profile(user)

    if username_generation_policy == UsernameGenerationPolicy.IDENTITY_CLAIM:
        return user.details.get("site_username", "")

    return ""


def get_or_create_provider_account(user, offering):
    """The provider-level account backing this user's access to ``offering``.

    Returns ``None`` when the offering is not in provider scope, or its customer
    has no ServiceProvider row — the caller then keeps the historical
    per-offering behaviour.

    The account is named and given its POSIX identity once; a second offering of
    the same provider finds the existing row, which is the whole point. Because
    ``posix_ids.principal_filter`` keys on the Waldur user, the UID and primary
    GID here are the same ones the user's offering accounts already hold.
    """
    if not offering.uses_provider_accounts:
        return None
    provider = offering.service_provider
    if provider is None:
        logger.warning(
            "Offering %s asks for provider-level accounts but its customer is not "
            "a service provider; falling back to a per-offering account.",
            offering,
        )
        return None

    account, created = accounts_models.ServiceProviderAccount.objects.get_or_create(
        service_provider=provider, user=user
    )
    if not account.username:
        username = generate_username(user, offering, account)
        if username:
            account.username = username
            account.state = OfferingUserStates.OK

    # Only mint the POSIX identity while the account is still missing it.
    # setup_linux_related_data rewrites homeDir unconditionally from the
    # offering's own homedir_prefix, so running it for every offering would let
    # the second one move a shared account's home -- and would silently discard
    # an operator's override, which the offering-user API is careful to keep.
    needs_posix_identity = created or not (account.backend_metadata or {}).get(
        "uidnumber"
    )
    if needs_posix_identity:
        setup_linux_related_data(account, offering)
    account.save()
    if created:
        logger.info("The provider account %s has been created", account)
    return account


def create_offering_user(user, offering, username=None, state=None):
    """Create this user's account on ``offering``, backed when the provider owns it.

    Under provider scope the account belongs to the ServiceProvider and the row
    created here is only the association that reads through it: username, UID,
    primary GID and home directory are decided once, on the provider account.
    Outside provider scope the historical per-offering behaviour is kept.

    ``username`` and ``state`` are what the caller would have used on its own --
    a remote sync knows the remote's name, the Rancher handler uses the Waldur
    username. Both are ignored under provider scope, where the provider account
    is the only thing entitled to decide them.

    Every creator has to go through here rather than calling
    ``OfferingUser.objects.create``: a row created unbacked on a provider-scoped
    offering stays unbacked until someone runs an adoption, which is the whole
    divergence provider scope exists to remove.

    Returns ``(offering_user, created)``.
    """
    provider_account = get_or_create_provider_account(user, offering)
    if provider_account is not None:
        offering_user, created = accounts_models.OfferingUser.objects.get_or_create(
            offering=offering,
            user=user,
            defaults={"service_provider_account": provider_account},
        )
        if created:
            logger.info(
                "The offering user %s has been created, backed by %s",
                offering_user,
                provider_account,
            )
        elif not offering_user.is_provider_backed:
            # defaults apply only on insert, so a row that predates provider
            # scope would stay unbacked for ever and the same person would hold
            # a backed and an unbacked account at the same provider.
            offering_user.service_provider_account = provider_account
            offering_user.pull_from_provider_account()
            offering_user.save(
                update_fields=[
                    "service_provider_account",
                    "username",
                    "backend_metadata",
                ]
            )
            logger.info(
                "The offering user %s has been adopted by %s",
                offering_user,
                provider_account,
            )
        return offering_user, created

    if username is None:
        # The row does not exist yet; the generator only needs the principal
        # behind it, and a UID it allocates now is the one the saved row reads
        # back in setup_linux_related_data.
        username = generate_username(
            user, offering, accounts_models.OfferingUser(offering=offering, user=user)
        )
    if state is None:
        state = (
            OfferingUserStates.OK if username else OfferingUserStates.CREATION_REQUESTED
        )
    offering_user, created = accounts_models.OfferingUser.objects.get_or_create(
        offering=offering,
        user=user,
        defaults={"username": username, "state": state},
    )
    if created:
        setup_linux_related_data(offering_user, offering)
        offering_user.save(update_fields=["backend_metadata"])
        logger.info("The offering user %s has been created", offering_user)
    return offering_user, created


def restore_provider_account(account) -> bool:
    """Bring a provider account that was on its way out back to OK.

    Returns whether anything changed. The username and POSIX identity are kept:
    a provider that parks departing entries re-enables them by name and uid, so
    minting new ones here would leave it a stranger to re-enable.
    """
    if account.state not in DELETION_FLOW_OFFERING_USER_STATES:
        return False
    old_state = account.get_state_display()
    account.restore()
    account.save(update_fields=["state"])
    logger.info(
        "The provider account %s has been restored from %s because the user "
        "regained access to one of the provider's offerings.",
        account,
        old_state,
    )
    return True


def restore_offering_user(offering_user) -> bool:
    """Bring a departed member's account back when they regain access.

    Returns whether anything changed; an account that is not in the deletion
    flow is left alone.

    The account comes back under the name it already has. Waldur-named policies
    (anonymized, waldur_username, ...) go straight to OK -- the name is a stable
    function of the person, and a provider that parked the directory entry on
    departure re-enables it when it sees the account live again. The same holds
    for an account whose deletion was only requested or begun under the
    service_provider policy. Only a service_provider-named account that was
    fully deleted, or one that never got a name, goes back to the provider as a
    creation request, since nothing is left to re-enable.

    A provider-backed row reads through its ServiceProviderAccount, so that is
    restored first and the row re-pulls its identity from it.
    """
    if offering_user.state not in DELETION_FLOW_OFFERING_USER_STATES:
        return False
    old_state = offering_user.get_state_display()
    offering = offering_user.offering

    if offering_user.is_provider_backed:
        restore_provider_account(offering_user.service_provider_account)
        offering_user.pull_from_provider_account()

    policy = offering.resolve_account_setting(
        "username_generation_policy", UsernameGenerationPolicy.SERVICE_PROVIDER
    )
    waldur_named = policy != UsernameGenerationPolicy.SERVICE_PROVIDER
    if waldur_named and not offering_user.username:
        offering_user.username = generate_username(
            offering_user.user, offering, offering_user
        )

    if offering_user.username and (
        waldur_named or offering_user.state != OfferingUserStates.DELETED
    ):
        offering_user.restore()
        what = "restored"
    else:
        offering_user.state = OfferingUserStates.CREATION_REQUESTED
        what = "requested again"
    # No update_fields: a username filled in above has to land too, and a full
    # save is what fires the state-change event the directory writers act on.
    offering_user.save()
    event_logger.emit(
        f"Account for user {event_logger.literal(offering_user.user.username)} in "
        f"offering {event_logger.literal(offering.name)} has been "
        f"{what} (was {event_logger.literal(old_state)}, now "
        f"{event_logger.literal(offering_user.get_state_display())}) because the "
        "user regained project access.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_UPDATED,
        event_context={"offering_user": offering_user},
        scopes=[offering, offering.customer],
    )
    return True


def provider_username_conflicts(service_provider, offerings=None) -> list[dict]:
    """Users whose offering accounts at this provider disagree about the username.

    Adopting provider-level accounts collapses each user's offering accounts onto
    one username. Where they already agree that is silent; where they differ, one
    of the names has to lose, and renaming a live POSIX account orphans every file
    it owns -- so the choice belongs to an operator, not to a tie-break rule here.

    Each candidate is reported with the evidence needed to choose: how many of the
    provider's offerings use it, whether any of those accounts belongs to a user
    with a live resource, and the home directory recorded for it.

    ``offerings`` narrows the check to those offerings of the provider, such as
    the ones sharing accounts once a single offering joins them.
    """
    offering_users = (
        accounts_models.OfferingUser.objects.filter(
            offering__customer_id=service_provider.customer_id
        )
        .exclude(username="")
        .exclude(username__isnull=True)
        .select_related("user", "offering")
    )
    if offerings is not None:
        offering_users = offering_users.filter(offering__in=offerings)

    by_user: dict[int, list] = defaultdict(list)
    for offering_user in offering_users:
        by_user[offering_user.user_id].append(offering_user)

    conflicts = []
    for accounts in by_user.values():
        usernames = {account.username for account in accounts}
        if len(usernames) < 2:
            continue

        # Resolved per offering, because "has a live resource" is a fact about the
        # offering the account belongs to, not about the provider as a whole.
        active_by_offering = {}
        for account in accounts:
            if account.offering_id not in active_by_offering:
                active_by_offering[account.offering_id] = (
                    posix_glauth._users_with_active_resources(
                        account.offering, [account]
                    )
                )

        candidates = []
        for username in sorted(usernames):
            matching = [a for a in accounts if a.username == username]
            candidates.append(
                {
                    "username": username,
                    "offering_count": len(matching),
                    "offering_uuids": sorted(a.offering.uuid.hex for a in matching),
                    "has_active_resources": any(
                        a.user_id in active_by_offering[a.offering_id] for a in matching
                    ),
                    "home_directories": sorted(
                        {
                            home_directory
                            for a in matching
                            if (
                                home_directory := (a.backend_metadata or {}).get(
                                    "homeDir"
                                )
                            )
                        }
                    ),
                }
            )

        user = accounts[0].user
        conflicts.append(
            {
                "user_uuid": user.uuid.hex,
                "user_username": user.username,
                "user_full_name": user.full_name,
                "candidates": candidates,
            }
        )

    return sorted(conflicts, key=lambda c: c["user_username"] or "")


def adopt_provider_accounts(
    service_provider, resolutions: dict | None = None, offerings=None
) -> dict:
    """Back every offering account at this provider with a provider-level account.

    ``resolutions`` maps a user uuid hex to the username an operator chose for a
    conflicted user. Users whose accounts already agree need no entry and are
    adopted without input.

    Refuses outright while any conflict is unresolved: adopting half a provider
    would leave the rest silently on the old per-offering behaviour, which is
    worse than not starting.

    ``offerings`` narrows the adoption to those offerings of the provider, as
    when a single offering joins the ones already sharing accounts.
    """
    resolutions = resolutions or {}
    with transaction.atomic():
        # Lock the provider row so a concurrent adoption (or a username edit that
        # would create a fresh conflict) serialises behind this one: checking
        # conflicts outside the transaction that resolves them is a TOCTOU.
        service_provider = (
            catalog_models.ServiceProvider.objects.select_for_update().get(
                pk=service_provider.pk
            )
        )
        return _adopt_provider_accounts_locked(service_provider, resolutions, offerings)


def _validate_adoption(service_provider, by_user, resolutions, offerings) -> None:
    """Refuse an adoption whose surviving usernames are not valid choices.

    A resolution must be one of the usernames reported for that user, and no
    two people may end up with one name at the provider -- neither two adopted
    now nor one of them and an existing provider account. Checked before
    anything is written, so a bad choice is a 400 that changes nothing instead
    of a unique-constraint failure half way through.
    """
    candidates = {
        conflict["user_uuid"]: {c["username"] for c in conflict["candidates"]}
        for conflict in provider_username_conflicts(service_provider, offerings)
    }
    invalid = {
        user_uuid: [
            _("%(username)s is not one of this user's usernames at the provider.")
            % {"username": username}
        ]
        for user_uuid, username in resolutions.items()
        if user_uuid in candidates and username not in candidates[user_uuid]
    }
    if invalid:
        raise serializers.ValidationError({"resolutions": invalid})

    planned = defaultdict(set)
    for accounts in by_user.values():
        user = accounts[0].user
        chosen = resolutions.get(user.uuid.hex) or next(
            (a.username for a in accounts if a.username), ""
        )
        if chosen:
            planned[chosen.lower()].add(user.id)
    clashes = {name for name, user_ids in planned.items() if len(user_ids) > 1}
    for name, user_ids in planned.items():
        if (
            accounts_models.ServiceProviderAccount.objects.filter(
                service_provider=service_provider, username__iexact=name
            )
            .exclude(user_id__in=user_ids)
            .exists()
        ):
            clashes.add(name)
    if clashes:
        raise serializers.ValidationError(
            {
                "usernames": sorted(clashes),
                "detail": _(
                    "Adopting would give these usernames to more than one person "
                    "at this provider. Rename one of the accounts first."
                ),
            }
        )


def _adopt_provider_accounts_locked(
    service_provider, resolutions: dict, offerings=None
) -> dict:
    """The body of :func:`adopt_provider_accounts`, run under the provider lock."""
    unresolved = [
        conflict
        for conflict in provider_username_conflicts(service_provider, offerings)
        if conflict["user_uuid"] not in resolutions
    ]
    if unresolved:
        # DRF's, not Django's: this surfaces straight to the operator as the
        # response body, and the conflict report is the useful half of it.
        raise serializers.ValidationError(
            {
                "conflicts": unresolved,
                "detail": _(
                    "Some users hold different usernames on different offerings of "
                    "this provider. Choose the surviving username for each before "
                    "adopting provider-level accounts."
                ),
            }
        )

    adopted = 0
    backed = 0
    offering_users = accounts_models.OfferingUser.objects.filter(
        offering__customer_id=service_provider.customer_id,
        service_provider_account__isnull=True,
    ).select_related("user")
    if offerings is not None:
        offering_users = offering_users.filter(offering__in=offerings)

    by_user: dict[int, list] = defaultdict(list)
    for offering_user in offering_users:
        by_user[offering_user.user_id].append(offering_user)

    _validate_adoption(service_provider, by_user, resolutions, offerings)

    for accounts in by_user.values():
        user = accounts[0].user
        chosen = resolutions.get(user.uuid.hex)
        if chosen is None:
            # No conflict, so any of them is the same answer.
            chosen = next((a.username for a in accounts if a.username), "")

        account, created = accounts_models.ServiceProviderAccount.objects.get_or_create(
            service_provider=service_provider,
            user=user,
            defaults={"username": chosen},
        )
        if created:
            adopted += 1
        source = next((a for a in accounts if a.username == chosen), accounts[0])
        if not account.backend_metadata:
            account.backend_metadata = dict(source.backend_metadata or {})
        if account.username != chosen:
            account.username = chosen
        account.state = source.state
        account.save()

        for offering_user in accounts:
            offering_user.service_provider_account = account
            offering_user.pull_from_provider_account()
            offering_user.save(
                update_fields=[
                    "service_provider_account",
                    "username",
                    "backend_metadata",
                ]
            )
            backed += 1

    logger.info(
        "Adopted %d provider account(s) at %s, backing %d offering account(s)",
        adopted,
        service_provider,
        backed,
    )
    return {"adopted": adopted, "backed": backed}


def propagate_provider_account(account) -> int:
    """Push a provider account's values down onto every offering user backing it.

    The columns on OfferingUser are a cache of the parent, not a second source of
    truth: ``OfferingUserFilter`` searches ``backend_metadata__uidnumber`` and the
    model orders by ``username``, so both have to follow. Returns how many rows
    actually changed.
    """
    updated = 0
    for offering_user in account.offering_users.all():
        if offering_user.pull_from_provider_account():
            offering_user.save(
                update_fields=["username", "backend_metadata", "modified"]
            )
            updated += 1
    if updated:
        logger.info(
            "Propagated provider account %s to %d offering user(s)",
            account.uuid.hex,
            updated,
        )
    return updated


# Failures of the database or its connection rather than of the account itself:
# worth retrying, and nothing a provider can act on.
TRANSIENT_ACCOUNT_ERRORS = (OperationalError, InterfaceError)

# How long one account's failure is reported only once.
ACCOUNT_FAILURE_REPORT_TIMEOUT = 24 * 60 * 60


class OfferingUserSyncError(Exception):
    """Some offering users could not be created or restored; the rest were."""


class TransientOfferingUserSyncError(OfferingUserSyncError):
    """At least one offering user failed on a transient error, so a retry may help."""


# The unique constraint an account's username clashes on when another account
# of the offering already holds it.
USERNAME_UNIQUE_CONSTRAINT = "marketplace_spaccount_unique_username"


def account_failure_reason(exc) -> str:
    """A reason the provider can read, without the exception's own text.

    The event is visible to the provider's organisation, and an exception's
    message can carry anything: Postgres's DETAIL line with constraint names,
    primary keys and another user's username, or URLs, hosts and SQL. The full
    exception stays in the log record of :func:`apply_account_step`.
    """
    if isinstance(exc, posix_ids.PosixIdPoolExhausted):
        return "the offering's UID/GID pool is exhausted"
    if isinstance(exc, IntegrityError) and USERNAME_UNIQUE_CONSTRAINT in str(exc):
        return "the username is already taken by another account"
    return "an unexpected error occurred; the Waldur log has the details"


def record_account_failure(user, offering, reason: str):
    """Keep the latest reason an account could not be created, for its warnings.

    Runs after the failed step's transaction has rolled back, so it is written on
    its own. Failing to record must not stop the failure from being reported.
    """
    now = timezone.now()
    try:
        failure, created = accounts_models.AccountCreationFailure.objects.get_or_create(
            offering=offering,
            user=user,
            defaults={"reason": reason, "first_failed_at": now, "last_failed_at": now},
        )
        if not created:
            failure.reason = reason
            failure.last_failed_at = now
            failure.save(update_fields=["reason", "last_failed_at"])
    except Exception:
        logger.exception(
            "Unable to record the account failure of %s on %s.", user, offering
        )


def clear_account_failure(user, offering):
    """Forget why an account could not be created, now that it exists."""
    accounts_models.AccountCreationFailure.objects.filter(
        offering=offering, user=user
    ).delete()


def report_account_failure(user, offering, exc):
    """Tell the offering's provider that an account could not be created.

    The reason is recorded on every failure (:func:`record_account_failure`),
    for the offering page to show. The event is emitted at most once a day per
    account: the periodic sync and every role or resource event retry the same
    account, and a provider needs to hear about a stuck account, not to be
    flooded by it.
    """
    reason = account_failure_reason(exc)
    record_account_failure(user, offering, reason)
    key = f"offering_user_creation_failed:{offering.uuid.hex}:{user.uuid.hex}"
    if not cache.add(key, True, timeout=ACCOUNT_FAILURE_REPORT_TIMEOUT):
        return
    try:
        event_logger.emit(
            f"Account for user {event_logger.literal(user.username)} in offering "
            f"{event_logger.literal(offering.name)} could not be created: "
            f"{event_logger.literal(reason)}",
            event_type=EventType.MARKETPLACE_OFFERING_USER_CREATION_FAILED,
            event_context={"user": user, "offering": offering, "reason": reason},
            scopes=[offering, offering.customer],
        )
    except Exception:
        # Nothing was reported: release the key so the next attempt reports it
        # instead of keeping the provider uninformed for a day.
        cache.delete(key)
        # Reporting must never turn one account's failure into everyone's.
        logger.exception(
            "Unable to report the account failure of %s on %s.", user, offering
        )


def apply_account_step(step, user, offering, failures: list):
    """Run ``step(user, offering)`` for one account, isolated from the others.

    The step runs in its own transaction, so a database error on this account
    cannot break the connection for the next one. A failure is logged with the
    user and offering, reported to the provider unless it is transient, and
    appended to ``failures``; the caller goes on with the next account and calls
    :func:`raise_for_account_failures` once every account has been tried.

    Returns what ``step`` returned, or ``None`` when it failed.
    """
    try:
        with transaction.atomic():
            return step(user, offering)
    except SoftTimeLimitExceeded:
        # The task ran out of time, not this account: stop the run instead of
        # reporting the account and going on until the hard kill.
        raise
    except Exception as exc:
        logger.exception(
            "Unable to create or restore the offering user of user %s (%s) on "
            "offering %s (%s).",
            user,
            user.uuid.hex,
            offering,
            offering.uuid.hex,
        )
        failures.append(exc)
        if not isinstance(exc, TRANSIENT_ACCOUNT_ERRORS):
            report_account_failure(user, offering, exc)
        return None


def raise_for_account_failures(failures: list, total: int):
    """Fail the run, after every account has been tried, if any of them failed.

    A transient failure raises :class:`TransientOfferingUserSyncError`, which the
    event tasks retry; any other raises :class:`OfferingUserSyncError`, which
    marks the task failed without a retry that would fail the same way.
    """
    if not failures:
        return
    message = (
        f"{len(failures)} of {total} offering users could not be created or "
        "restored; see the log for each."
    )
    if any(isinstance(exc, TRANSIENT_ACCOUNT_ERRORS) for exc in failures):
        raise TransientOfferingUserSyncError(message)
    raise OfferingUserSyncError(message)


def _sync_offering_user(user, offering):
    """Create the member's missing account, or bring back one on its way out."""
    offering_user = accounts_models.OfferingUser.objects.filter(
        user=user, offering=offering
    ).first()
    if offering_user is None:
        # create_offering_user generates the username and sets the state
        # to OK when one is known at creation time.
        _, created = create_offering_user(user, offering)
        return "created" if created else None
    # The member still holds a live resource here, so an account on its
    # way out -- however far along -- is brought back rather than left to
    # finish deleting.
    return "restored" if restore_offering_user(offering_user) else None


def user_offerings_mapping(offerings):
    resources = resources_models.Resource.objects.filter(
        state=ResourceStates.OK, offering__in=offerings
    )
    resource_ids = resources.values_list("id", flat=True)

    project_ids = resources.values_list("project_id", flat=True)
    projects = structure_models.Project.objects.filter(id__in=project_ids)

    user_offerings_set = set()

    for project in projects:
        users = project.get_users()

        # The relation belongs to marketplace, which structure may not import.
        project_resources = project.resource_set.filter(  # ty: ignore[missing-attribute]
            id__in=resource_ids
        )
        project_offering_ids = project_resources.values_list("offering_id", flat=True)
        project_offerings = catalog_models.Offering.objects.filter(
            id__in=project_offering_ids
        )

        for user in users:
            for offering in project_offerings:
                if (
                    OfferingAccessSettings.load().enforce_user_consent_for_offerings
                    and offering.has_terms_of_service()
                ):
                    if catalog_models.UserOfferingConsent.objects.filter(
                        user=user,
                        offering=offering,
                        revocation_date__isnull=True,
                    ).exists():
                        user_offerings_set.add((user, offering))
                else:
                    user_offerings_set.add((user, offering))

    # One account that cannot be created must not stop the others: every pair
    # is tried, and the run fails only afterwards.
    outcomes = defaultdict(int)
    failures = []
    for user, offering in user_offerings_set:
        outcome = apply_account_step(_sync_offering_user, user, offering, failures)
        if outcome:
            outcomes[outcome] += 1
    logger.info(
        "Offering user sync: %s created, %s restored, %s failed, of %s accounts.",
        outcomes["created"],
        outcomes["restored"],
        len(failures),
        len(user_offerings_set),
    )
    raise_for_account_failures(failures, len(user_offerings_set))


# Mapping from User model field names to attribute "gate" names
# used by OfferingUserAttributeConfig (expose_<attribute_name>).
# Shared between handlers.py (pub/sub) and profile completeness filtering.
USER_FIELD_TO_ATTRIBUTE = {
    "first_name": "full_name",
    "last_name": "full_name",
    "email": "email",
    "phone_number": "phone_number",
    "organization": "organization",
    "job_title": "job_title",
    "affiliations": "affiliations",
    "gender": "gender",
    "civil_number": "civil_number",
    "birth_date": "birth_date",
    "personal_title": "personal_title",
    "place_of_birth": "place_of_birth",
    "address": "address",
    "country_of_residence": "country_of_residence",
    "nationality": "nationality",
    "nationalities": "nationalities",
    "organization_country": "organization_country",
    "organization_type": "organization_type",
    "eduperson_assurance": "eduperson_assurance",
    "identity_source": "identity_source",
    "registration_method": "registration_method",
    "uid_number": "uid_number",
    "primary_gid": "primary_gid",
}


def _is_user_field_empty(user, field_name):
    """Check if a User model field value is considered empty.

    - CharField/EmailField: "" or None
    - JSONField: [] or None
    - PositiveSmallIntegerField/DateField: None
    """
    value = getattr(user, field_name, None)
    if value is None:
        return True
    if isinstance(value, str) and value == "":
        return True
    if isinstance(value, list) and value == []:
        return True
    return False


def get_missing_profile_attributes(user, exposed_attributes):
    """Return list of attribute names the user hasn't filled in.

    Args:
        user: User model instance
        exposed_attributes: list of attribute names (e.g. ["email", "full_name"])

    Returns:
        List of attribute names that are empty on the user's profile.
    """
    attr_to_fields = _build_attribute_to_user_fields()
    missing = []
    for attr_name in exposed_attributes:
        user_fields = attr_to_fields.get(attr_name)
        if not user_fields:
            continue
        if len(user_fields) > 1:
            # full_name: incomplete only when ALL sub-fields are empty
            if all(_is_user_field_empty(user, uf) for uf in user_fields):
                missing.append(attr_name)
        else:
            if _is_user_field_empty(user, user_fields[0]):
                missing.append(attr_name)
    return missing


def _build_attribute_to_user_fields():
    """Invert USER_FIELD_TO_ATTRIBUTE: attribute_name -> [user_field_names]."""
    result = defaultdict(list)
    for user_field, attr_name in USER_FIELD_TO_ATTRIBUTE.items():
        result[attr_name].append(user_field)
    # username is not in USER_FIELD_TO_ATTRIBUTE (not change-tracked)
    if "username" not in result:
        result["username"] = ["username"]
    return dict(result)


def _is_field_empty_q(user_field_name):
    """Return a Q object that matches when the given User field is empty.

    The "empty" definition depends on the field type:
    - CharField/EmailField: "" or NULL
    - JSONField: [] or NULL
    - PositiveSmallIntegerField/DateField: NULL
    """
    field = User._meta.get_field(user_field_name)
    prefix = f"user__{user_field_name}"

    if isinstance(field, models_module.CharField | models_module.EmailField):
        return Q(**{prefix: ""}) | Q(**{f"{prefix}__isnull": True})
    elif isinstance(field, models_module.JSONField):
        return Q(**{prefix: []}) | Q(**{f"{prefix}__isnull": True})
    else:
        # DateField, PositiveSmallIntegerField, etc.
        return Q(**{f"{prefix}__isnull": True})


def build_incomplete_profile_q():
    """Build a Q object matching OfferingUsers with incomplete profiles.

    An OfferingUser is "incomplete" when:
    1. The offering has an OfferingUserAttributeConfig
    2. At least one exposed attribute's corresponding User field(s) are empty

    For `full_name`, both first_name AND last_name must be empty for it
    to be considered incomplete (since full_name = first_name + last_name).
    """
    attr_to_fields = _build_attribute_to_user_fields()
    incomplete_q = Q()

    for attr_name, user_fields in attr_to_fields.items():
        config_flag = f"offering__user_attribute_config__expose_{attr_name}"

        if len(user_fields) > 1:
            # full_name case: both first_name AND last_name must be empty
            all_empty = Q()
            for uf in user_fields:
                all_empty &= _is_field_empty_q(uf)
            incomplete_q |= Q(**{config_flag: True}) & all_empty
        else:
            incomplete_q |= Q(**{config_flag: True}) & _is_field_empty_q(user_fields[0])

    return incomplete_q


def _active_offering_consent_q(offering, prefix=""):
    return Q(
        **{
            f"{prefix}offering_consents__offering": offering,
            f"{prefix}offering_consents__revocation_date__isnull": True,
        }
    )


def filter_users_with_active_offering_consent(users, offering):
    return users.filter(_active_offering_consent_q(offering)).distinct()


def filter_offering_users_queryset_by_consent(queryset, offering=None):
    """Exclude OfferingUsers without active consent when ToS enforcement is on.

    Mirrors the predicate used by ``get_allowed_offering_users_for_user`` /
    ``list_customer_users``: keep rows for offerings without an active ToS, or
    where the linked user has an unrevoked consent for that offering.

    When ``offering`` is passed (single-offering callers such as glauth), skip
    the filter entirely if that offering has no active ToS.
    """
    if not OfferingAccessSettings.load().enforce_user_consent_for_offerings:
        return queryset

    if offering is not None:
        if not offering.has_terms_of_service():
            return queryset
        return queryset.filter(
            user__offering_consents__offering=offering,
            user__offering_consents__revocation_date__isnull=True,
        ).distinct()

    return queryset.filter(
        ~Q(offering__terms_of_service_configs__is_active=True)
        | Q(
            user__offering_consents__offering=F("offering"),
            user__offering_consents__revocation_date__isnull=True,
        )
    ).distinct()


def offering_consent_is_enforced(offering) -> bool:
    """Whether the Terms of Service gate is on for this offering.

    True when enforcement is enabled and the offering has an active Terms of
    Service. It does not check whether any user has accepted those terms.
    """
    if not OfferingAccessSettings.load().enforce_user_consent_for_offerings:
        return False
    return offering.has_terms_of_service()


def get_robot_account_linkable_users(resource):
    """Users a robot account on ``resource`` may newly link.

    The same set ``RobotAccountSerializer.validate`` accepts: project and
    organization users of the resource and users with a role on the resource
    or one of its resource projects, narrowed to users with active consent
    while the offering's Terms of Service gate is on.
    """
    users = get_resource_users(resource)
    if offering_consent_is_enforced(resource.offering):
        users = filter_users_with_active_offering_consent(users, resource.offering)
    return users


def should_filter_provider_resource_team_by_consent(user, offering) -> bool:
    if user.is_staff or user.is_support:
        return False
    return offering_consent_is_enforced(offering)


def robot_account_caller_scopes(user):
    """Customer and project ids the caller holds a role on."""
    return set(get_connected_customers(user)), set(get_connected_projects(user))


def is_on_consuming_side(resource, scopes) -> bool:
    """Whether the caller reaches the resource through its consuming project or organization."""
    customer_ids, project_ids = scopes
    return (
        resource.project.customer_id in customer_ids
        or resource.project_id in project_ids
    )


def is_provider_gated_for_offering(user, offering, scopes) -> bool:
    """Whether the caller is a service provider for the offering and the consent gate is on."""
    if not should_filter_provider_resource_team_by_consent(user, offering):
        return False
    customer_ids, _ = scopes
    return offering.customer_id in customer_ids


def should_hide_unconsented_robot_account_users(user, resource) -> bool:
    """Hide non-consenting users when a service provider reads a robot account.

    Consent gating applies only to callers who belong to the offering's provider
    organization, under the same conditions as the provider resource team. A
    caller who is also on the consuming side, such as the owner of an
    organization that consumes its own offering, sees every linked user.
    """
    scopes = robot_account_caller_scopes(user)
    if not is_provider_gated_for_offering(user, resource.offering, scopes):
        return False
    return not is_on_consuming_side(resource, scopes)


def active_offering_consent_user_ids(users, offering):
    users = [user for user in users if user is not None]
    if not users:
        return set()
    return set(
        filter_users_with_active_offering_consent(
            core_models.User.objects.filter(id__in={user.id for user in users}),
            offering,
        ).values_list("id", flat=True)
    )


def users_with_active_offering_consent(users, offering):
    users = [user for user in users if user is not None]
    consented_ids = active_offering_consent_user_ids(users, offering)
    return [user for user in users if user.id in consented_ids]


def retain_robot_account_users_hidden_from_caller(
    instance, validated_data, caller, consented_ids
):
    """Keep links a provider cannot see when they save a redacted payload.

    The edit form sends the users and responsible user it just loaded. A
    provider read omits people without consent, so writing that list back
    would detach them.
    """
    if instance is None or not should_hide_unconsented_robot_account_users(
        caller, instance.resource
    ):
        return
    if "users" in validated_data:
        kept = list(validated_data["users"])
        kept_ids = {user.id for user in kept}
        for user in instance.users.all():
            if user.id not in consented_ids and user.id not in kept_ids:
                kept.append(user)
                kept_ids.add(user.id)
        validated_data["users"] = kept
    if "responsible_user" in validated_data and not validated_data.get(
        "responsible_user"
    ):
        current = instance.responsible_user if instance.responsible_user_id else None
        if current is not None and current.id not in consented_ids:
            validated_data["responsible_user"] = current


def user_roles_for_provider_caller(caller, scope, offering, user=None):
    """Role rows on ``scope``, without users who have not accepted the offering terms."""
    return filter_user_roles_by_offering_consent(
        get_permissions(scope, user), caller, offering
    )


def filter_user_roles_by_offering_consent(queryset, user, offering):
    """Drop role rows whose user has no active consent, for provider callers."""
    if not should_filter_provider_resource_team_by_consent(user, offering):
        return queryset
    return queryset.filter(_active_offering_consent_q(offering, "user__")).distinct()
