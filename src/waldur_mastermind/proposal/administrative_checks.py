"""The automatic administrative checks the proposal app itself provides, and
storing their results.

The registry is ``submission_checks`` (its "Administrative checks" half). A
call names the checks it runs, with their parameters, in
``Call.administrative_checks``; ``run_and_store`` runs them on a proposal and
keeps the latest result of each as a ``ProposalAdministrativeCheckResult``.
They run after a proposal is submitted (``tasks.run_administrative_checks``)
and whenever a call manager asks. They inform the administrative check and
never refuse a submission or decide a step.

Who is checked: the proposal's team as it stands -- everyone holding an active
role on it -- or only its managers (the principal investigator), as the call
says. Invitations not yet accepted are nobody yet and are not checked.

Where the values come from: the applicant's organization is not a Waldur
organization (``Customer``) -- a proposal has none, and the project it creates
goes under the call manager's -- so both checks read the person's identity
attributes:

- the organization's country is ``User.organization_country``, asserted by the
  identity provider (``org_reg_country``/``org_country``) or entered in the
  profile where the registration method lets the user edit it;
- the organization's domain is what the identity provider asserts:
  ``schacHomeOrganization`` (stored in ``User.organization`` when it is a
  domain) and the scopes of the scoped affiliations (``User.affiliations``,
  ``member@example.org``). Waldur stores no list of email domains for an
  organization. ``User.organization`` counts only when the identity provider
  asserts it (the profile is protected): an organization the user typed in
  themselves proves nothing about their address, and leaves them a warning.
  Affiliations are never the user's to edit. Domains are compared in their
  IDNA (punycode) form, so ``bücher.de`` and ``xn--bcher-kva.de`` are one.

Each person's ``source`` in a result says whether the value is the identity
provider's (the profile is protected) or the user's own.
"""

import re

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core.validators import validate_iso_3166_alpha2
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_mastermind.proposal import models, submission_checks
from waldur_mastermind.proposal.enums import AdministrativeCheckStatuses as Statuses
from waldur_mastermind.proposal.enums import worst_administrative_check

ORGANIZATION_COUNTRY = "organization_country"
EMAIL_DOMAIN = "email_domain"

SOURCE_IDENTITY_PROVIDER = "identity_provider"
SOURCE_PROFILE = "profile"

# A DNS name: what schacHomeOrganization holds, unlike a free-text name. In
# IDNA form, so an internationalized top-level domain starts with xn--.
_DOMAIN = re.compile(
    r"^(?=.{4,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z]{2,63}|xn--[a-z0-9-]{0,58}[a-z0-9])$"
)


# -- who is checked -------------------------------------------------------------


def team_members(proposal, managers_only=False):
    """``[(user, [role names])]`` of the proposal's team now, the managers
    first, each user once."""
    roles = (
        UserRole.objects.filter(
            is_active=True,
            content_type__app_label="proposal",
            content_type__model="proposal",
            object_id=proposal.pk,
            user__is_active=True,
        )
        .select_related("user", "role", "role__template")
        .order_by("user__username", "id")
    )
    members: dict[int, tuple] = {}
    for user_role in roles:
        role = user_role.role
        template = role.template
        name = template.name if template is not None else role.name
        user = user_role.user
        user, names = members.setdefault(user.pk, (user, []))
        if name not in names:
            names.append(name)

    def is_manager(names):
        return RoleEnum.PROPOSAL_MANAGER in names

    result = [
        (user, names)
        for user, names in members.values()
        if not managers_only or is_manager(names)
    ]
    result.sort(key=lambda member: not is_manager(member[1]))
    return result


def _source(user) -> str:
    if user.should_protect_user_details:
        return SOURCE_IDENTITY_PROVIDER
    return SOURCE_PROFILE


def _person(user, roles) -> dict:
    return {
        "user_uuid": user.uuid.hex,
        "full_name": user.full_name or user.username,
        "roles": roles,
        "source": _source(user),
    }


def _summarise(people, passed, warned, failed) -> tuple[str, str]:
    status = worst_administrative_check(person["status"] for person in people)
    if not people:
        return Statuses.WARNING, str(_("The proposal has nobody on its team."))
    if status == Statuses.FAIL:
        names = ", ".join(
            p["full_name"] for p in people if p["status"] == Statuses.FAIL
        )
        return status, str(failed) % {"names": names}
    if status == Statuses.WARNING:
        names = ", ".join(
            p["full_name"] for p in people if p["status"] == Statuses.WARNING
        )
        return status, str(warned) % {"names": names}
    return status, str(passed) % {"count": len(people)}


class TeamParamsSerializer(serializers.Serializer):
    managers_only = serializers.BooleanField(
        default=False,
        help_text=(
            "Check only the proposal's managers (the principal investigator), "
            "not the rest of the team."
        ),
    )


# -- organization country -------------------------------------------------------


class CountryParamsSerializer(TeamParamsSerializer):
    countries = serializers.ListField(
        child=serializers.CharField(
            max_length=2, validators=[validate_iso_3166_alpha2]
        ),
        allow_empty=False,
        help_text=(
            "ISO 3166-1 alpha-2 codes of the countries whose organizations "
            "the call accepts, e.g. the Horizon Europe member and associated "
            "countries."
        ),
    )

    def validate_countries(self, value):
        return sorted({code.upper() for code in value})


def organization_country(proposal, params) -> submission_checks.CheckResult:
    """Each person's organization is in one of the call's countries."""
    countries = set(params["countries"])
    people = []
    for user, roles in team_members(proposal, params.get("managers_only", False)):
        country = (user.organization_country or "").upper()
        person = _person(user, roles)
        person["value"] = country
        if not country:
            person["status"] = Statuses.WARNING
        elif country in countries:
            person["status"] = Statuses.PASS
        else:
            person["status"] = Statuses.FAIL
        people.append(person)
    status, detail = _summarise(
        people,
        passed=_(
            "The organizations of all %(count)s people are in the call's countries."
        ),
        warned=_("The organization country of %(names)s is not known."),
        failed=_("The organization of %(names)s is outside the call's countries."),
    )
    return submission_checks.CheckResult(
        status=status, detail=detail, data={"people": people}
    )


# -- email domain ---------------------------------------------------------------


def normalize_domain(value) -> str:
    """``value`` as a lower-case ASCII domain, internationalized labels in
    their IDNA (punycode) form; empty when it is none."""
    value = (value or "").strip().rstrip(".").lower()
    if not value:
        return ""
    try:
        value = value.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return ""
    return value if _DOMAIN.match(value) else ""


def organization_asserted(user) -> bool:
    """Whether ``user``'s organization is the identity provider's, not one
    they entered in their profile."""
    return _source(user) == SOURCE_IDENTITY_PROVIDER


def organization_domains(user) -> list[str]:
    """The domains the identity provider asserts for ``user``'s organization:
    ``schacHomeOrganization`` -- unless the user entered the organization
    themselves -- and the scopes of the scoped affiliations."""
    domains = []
    if organization_asserted(user):
        organization = normalize_domain(user.organization)
        if organization:
            domains.append(organization)
    for affiliation in user.affiliations or []:
        if isinstance(affiliation, str) and "@" in affiliation:
            scope = normalize_domain(affiliation.rsplit("@", 1)[1])
            if scope and scope not in domains:
                domains.append(scope)
    return domains


def _self_declared_domain(user) -> bool:
    """Whether ``user`` typed a domain into their own organization field."""
    return not organization_asserted(user) and bool(normalize_domain(user.organization))


EMAIL_DOMAIN_UNKNOWN = _(
    "The email domain or the organization's domain of %(names)s is not known."
)
# Of one person, and of those named, whose organization is their own entry.
SELF_DECLARED_ORGANIZATION = _(
    "The organization is self-declared in the profile, not asserted by an "
    "identity provider, so it proves nothing about the email address."
)
SELF_DECLARED_ORGANIZATIONS = _(
    "The organization of %(names)s is self-declared in the profile, not "
    "asserted by an identity provider."
)


def _under(domain, parent) -> bool:
    return domain == parent or domain.endswith("." + parent)


def email_domain(proposal, params) -> submission_checks.CheckResult:
    """Each person's email address is in their organization's domain, or a
    subdomain of it."""
    people = []
    self_declared = []
    unknown = []
    for user, roles in team_members(proposal, params.get("managers_only", False)):
        email = (user.email or "").strip()
        domain = normalize_domain(email.rsplit("@", 1)[1]) if "@" in email else ""
        domains = organization_domains(user)
        person = _person(user, roles)
        person["value"] = domain
        person["organization_domains"] = domains
        if domain and not domains and _self_declared_domain(user):
            person["status"] = Statuses.WARNING
            person["detail"] = str(SELF_DECLARED_ORGANIZATION)
            self_declared.append(person["full_name"])
        elif not domain or not domains:
            person["status"] = Statuses.WARNING
            unknown.append(person["full_name"])
        elif any(_under(domain, parent) for parent in domains):
            person["status"] = Statuses.PASS
        else:
            person["status"] = Statuses.FAIL
        people.append(person)
    status, detail = _summarise(
        people,
        passed=_(
            "The email addresses of all %(count)s people are in their organization's domain."
        ),
        warned=EMAIL_DOMAIN_UNKNOWN,
        failed=_(
            "The email address of %(names)s is outside their organization's domain."
        ),
    )
    if status == Statuses.WARNING and self_declared:
        sentences = [(SELF_DECLARED_ORGANIZATIONS, self_declared)]
        if unknown:
            sentences.insert(0, (EMAIL_DOMAIN_UNKNOWN, unknown))
        detail = " ".join(
            str(sentence) % {"names": ", ".join(names)} for sentence, names in sentences
        )
    return submission_checks.CheckResult(
        status=status, detail=detail, data={"people": people}
    )


BUILT_IN_CHECKS = (
    submission_checks.AdministrativeCheck(
        key=ORGANIZATION_COUNTRY,
        name="Organization country",
        description=(
            "The organization of the principal investigator and of each team "
            "member is in one of the call's countries (the user's "
            "organization country)."
        ),
        run=organization_country,
        params_serializer=CountryParamsSerializer,
    ),
    submission_checks.AdministrativeCheck(
        key=EMAIL_DOMAIN,
        name="Email domain",
        description=(
            "The email address of the principal investigator and of each team "
            "member is in the domain their identity provider gives for their "
            "organization."
        ),
        run=email_domain,
        params_serializer=TeamParamsSerializer,
    ),
)


def register_built_in_checks():
    """Called from ``ProposalConfig.ready()``."""
    for check in BUILT_IN_CHECKS:
        submission_checks.register_administrative_check(check)


# -- running and storing --------------------------------------------------------


def runs_checks(call) -> bool:
    """Whether the call runs any administrative check."""
    return bool(call.administrative_checks)


def _lock_proposal(proposal):
    # of=("self",): Proposal orders by its round, and a bare FOR UPDATE would
    # lock the joined round row as well.
    return (
        models.Proposal.objects.select_for_update(of=("self",))
        .order_by()
        .only("pk", "administrative_checks_run")
        .get(pk=proposal.pk)
    )


def _start_run(proposal) -> int:
    """Number a new run of the checks on ``proposal`` and return its number."""
    with transaction.atomic():
        locked = _lock_proposal(proposal)
        run = locked.administrative_checks_run + 1
        models.Proposal.objects.filter(pk=proposal.pk).update(
            administrative_checks_run=run
        )
    return run


def run_and_store(proposal) -> list:
    """Run the call's administrative checks on ``proposal`` and replace its
    stored results with theirs. Returns the stored results, in order.

    A run takes a number when it starts, before it reads anything. Of two runs
    at once the one that started later read the newer team and profiles, so
    only the run holding the latest number stores its results: an earlier one
    finishing after it leaves them alone. The numbers come from the database
    row, not from a clock, so hosts whose clocks differ cannot reorder runs,
    and a run that stored no results still counts."""
    run = _start_run(proposal)
    started = timezone.now()
    config = proposal.round.call.administrative_checks
    results = submission_checks.run_administrative_checks(proposal, config)
    with transaction.atomic():
        # Two runs at once write one after the other, not into each other.
        latest_run = _lock_proposal(proposal).administrative_checks_run
        current = proposal.administrative_check_results.all()
        if latest_run != run:
            return list(current)
        keys = [key for key, _result in results]
        proposal.administrative_check_results.exclude(check_key__in=keys).delete()
        stored = []
        for order, (key, result) in enumerate(results):
            row, _created = (
                models.ProposalAdministrativeCheckResult.objects.update_or_create(
                    proposal=proposal,
                    check_key=key,
                    defaults={
                        "order": order,
                        "status": result.status,
                        "detail": result.detail,
                        "data": result.data,
                        "checked_at": started,
                    },
                )
            )
            stored.append(row)
    return stored
