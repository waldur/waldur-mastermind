"""Checks another app adds to what a proposal must pass before submission.

The proposal app's own rules live in ``ProposalViewSet.submit_validators``,
the re-checks under the row lock in ``submit`` and ``Proposal.can_submit``.
An app with a rule of its own registers it here, from its
``AppConfig.ready()``, rather than editing those lists::

    from waldur_mastermind.proposal import submission_checks

    def forms_answered(proposal):
        if not all_forms_answered(proposal):
            return "Fill in every form before submitting."
        return None

    submission_checks.register_submission_check("forms", forms_answered)

A check takes the proposal and returns a reason to show the applicant, or
``None`` when the proposal passes. It is consulted wherever the built-in rules
are: by ``Proposal.can_submit`` (the ``can_submit`` the form reads), by the
submit validators, again under the proposal's row lock in ``submit``, and --
when it names the ``parts`` it depends on -- by ``can_submit_changes`` and
``submit_changes``. A refused request is a 400 with ``{key: [reason]}``.
Changes to a post-award run (an extension request, a final report) leave the
accepted proposal as it was and do not consult them.

The reason is visible to anyone who can retrieve the proposal, as
``can_submit.error``, and is the body of the 400. Say what the applicant has
to do; never embed internal data in it (other proposals or users,
configuration, an exception's text).

A check runs for every proposal whose ``can_submit`` is serialised, list views
included, so it must be cheap. It should not raise: one that does is logged
and counts as a failure with a generic reason, so the proposal cannot be
submitted but can still be read.

The dry run of a call's workflow submits a synthetic proposal and does not
consult these checks.

Administrative checks
---------------------

The second half of this module is a registry of checks that *inform* rather
than refuse: the automatic part of a call's administrative check. Such a check
runs once the proposal is submitted, and again whenever a call manager asks,
and its result -- pass, warning or fail, with a detail and per-person data --
is stored on the proposal for whoever does the administrative check. It never
holds a submission back and never decides a step: a proposal failing every
administrative check is still submitted and still waits for a person.

An administrative check runs only on the calls that configure it
(``Call.administrative_checks``), with the parameters each call gives it::

    submission_checks.register_administrative_check(
        AdministrativeCheck(
            key="organization_country",
            name="Organization country",
            description="...",
            run=organization_country,                # (proposal, params) -> CheckResult
            params_serializer=CountryParamsSerializer,
        )
    )

``run_administrative_checks`` runs a call's configured checks and returns
their results; storing them is ``administrative_checks.run_and_store``.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions

from waldur_mastermind.proposal.enums import (
    AdministrativeCheckStatuses,
    ChangeRequestParts,
)

logger = logging.getLogger(__name__)

Check = Callable[[Any], str | None]

# The reason of a check that raised: nothing of the error reaches the reader.
CHECK_ERROR_MESSAGE = _(
    "This proposal cannot be submitted right now. Try again later or contact support."
)

# The parts a check may name: those a request for changes to the proposal
# can unlock (change_requests.unlockable_parts). A post-award run's parts are
# not among them: changes to a run do not consult these checks.
CHECKABLE_PARTS = frozenset(
    ChangeRequestParts.OTHER_PARTS
    + tuple(
        ChangeRequestParts.field(name)
        for name in ChangeRequestParts.FIELDS + (ChangeRequestParts.DURATION_FIELD,)
    )
)


@dataclass(frozen=True)
class SubmissionCheck:
    key: str
    check: Check
    # The ChangeRequestParts the check depends on, or None when it applies to
    # the first submission only.
    parts: frozenset[str] | None = None

    def applies_to_changes(self, unlocked_parts) -> bool:
        return self.parts is not None and bool(self.parts & set(unlocked_parts))


# Keyed by the check's key; a dict keeps registration order.
_checks: dict[str, SubmissionCheck] = {}


def register_submission_check(
    key: str, check: Check, parts: Iterable[str] | None = None
) -> None:
    """Register ``check(proposal) -> str | None`` under ``key``.

    ``parts`` names the ``ChangeRequestParts`` the check depends on: with
    them, it is also checked when changes are submitted with one of those
    parts unlocked; without, only on the first submission. A part outside
    ``CHECKABLE_PARTS`` -- a typo, or a post-award run's part -- is a
    ``ValueError``: the check would never apply to changes.

    Registering a key again replaces its check and keeps its place, so a
    module reloaded in tests registers it once.
    """
    if not key or not isinstance(key, str):
        raise ValueError("A submission check needs a non-empty string key.")
    if not callable(check):
        raise TypeError(f"Submission check {key!r} is not callable.")
    if parts is not None:
        if isinstance(parts, str):
            # A bare string would be read as a set of its characters.
            raise TypeError(
                f"Submission check {key!r}: parts must be a collection of "
                "ChangeRequestParts, not a string."
            )
        parts = frozenset(parts)
        if not parts:
            raise ValueError(
                f"Submission check {key!r}: pass parts=None, not an empty "
                "collection, for a check on the first submission only."
            )
        unknown = parts - CHECKABLE_PARTS
        if unknown:
            raise ValueError(
                f"Submission check {key!r}: unknown parts {sorted(unknown)}; "
                f"expected some of {sorted(CHECKABLE_PARTS)}."
            )
    _checks[key] = SubmissionCheck(key=key, check=check, parts=parts)


def unregister_submission_check(key: str) -> None:
    """Remove the check registered under ``key``, if any."""
    _checks.pop(key, None)


def registered_checks() -> list[SubmissionCheck]:
    """The registered checks, in registration order."""
    return list(_checks.values())


def first_failure(proposal, parts=None) -> tuple[str, str] | None:
    """The key and reason of the first registered check ``proposal`` fails.

    With ``parts`` -- the parts unlocked by open requests for changes --
    only the checks depending on one of them are run; without, all of them
    (the first submission).

    A check that raises is logged and counts as failed, with a generic
    reason: submission stays closed, and the proposal -- whose
    ``can_submit`` runs the checks -- can still be read.
    """
    for registered in list(_checks.values()):
        if parts is not None and not registered.applies_to_changes(parts):
            continue
        try:
            reason = registered.check(proposal)
        except Exception:
            logger.exception(
                "Submission check %r failed on proposal %s.",
                registered.key,
                getattr(proposal, "uuid", None),
            )
            return registered.key, CHECK_ERROR_MESSAGE
        if reason:
            return registered.key, reason
    return None


def validate(proposal, parts=None) -> None:
    """Raise a ``ValidationError`` ``{key: [reason]}`` for the first
    registered check ``proposal`` fails. ``parts`` as in ``first_failure``."""
    failure = first_failure(proposal, parts)
    if failure:
        key, reason = failure
        raise exceptions.ValidationError({key: [reason]})


# -- administrative checks: inform, never refuse --------------------------------


@dataclass(frozen=True)
class CheckResult:
    """What an administrative check found on one proposal.

    ``detail`` is one sentence for the call manager; ``data`` what it was
    worked out from, for a list of who passed and who did not.
    """

    status: str
    detail: str = ""
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class AdministrativeCheck:
    key: str
    name: str
    description: str
    # run(proposal, params) -> CheckResult, params validated by
    # params_serializer (an empty dict without one).
    run: Callable[[Any, dict], CheckResult]
    params_serializer: Any = None

    def validate_params(self, params) -> dict:
        """``params`` as the check reads them, or a ``ValidationError``."""
        if self.params_serializer is None:
            if params:
                raise exceptions.ValidationError(_("This check takes no parameters."))
            return {}
        serializer = self.params_serializer(data=params or {})
        serializer.is_valid(raise_exception=True)
        return dict(serializer.validated_data)


def describe_params(check: AdministrativeCheck) -> list[dict]:
    """The parameters ``check`` takes, for a configuration form."""
    if check.params_serializer is None:
        return []
    return [
        {
            "name": name,
            "type": type(field).__name__,
            "required": bool(field.required),
            "help_text": str(field.help_text or ""),
        }
        for name, field in check.params_serializer().fields.items()
    ]


def administrative_check_catalog() -> list[dict]:
    """The registered administrative checks, for the call configuration."""
    return [
        {
            "key": check.key,
            "name": check.name,
            "description": check.description,
            "params": describe_params(check),
        }
        for check in _administrative_checks.values()
    ]


# The result of a check that raised: nothing of the error reaches the reader.
ADMINISTRATIVE_CHECK_ERROR = _("The check could not be run. Run it again later.")
# The result of an entry of the call's configuration the check cannot run
# with: one stored before it was validated, or params a check no longer takes.
ADMINISTRATIVE_CHECK_MISCONFIGURED = _(
    "The call's configuration of this check is not valid. Correct it in the "
    "call's administrative checks."
)

_administrative_checks: dict[str, AdministrativeCheck] = {}


def register_administrative_check(check: AdministrativeCheck) -> None:
    """Register ``check`` under its key; registering a key again replaces it."""
    if not check.key or not isinstance(check.key, str):
        raise ValueError("An administrative check needs a non-empty string key.")
    if not callable(check.run):
        raise TypeError(f"Administrative check {check.key!r} is not callable.")
    _administrative_checks[check.key] = check


def unregister_administrative_check(key: str) -> None:
    _administrative_checks.pop(key, None)


def registered_administrative_checks() -> list[AdministrativeCheck]:
    """The registered administrative checks, in registration order."""
    return list(_administrative_checks.values())


def get_administrative_check(key: str) -> AdministrativeCheck | None:
    return _administrative_checks.get(key)


def validate_administrative_checks_config(config) -> list[dict]:
    """A call's ``administrative_checks`` as stored: a list of
    ``{"key": ..., "params": {...}}``, each key registered and named once,
    the params as the check validates them. Raises ``ValidationError``
    naming the entry at fault."""
    if config in (None, ""):
        return []
    if not isinstance(config, list):
        raise exceptions.ValidationError(_("Expected a list of checks."))
    normalized = []
    seen = set()
    for index, entry in enumerate(config):
        if not isinstance(entry, dict) or not isinstance(entry.get("key"), str):
            raise exceptions.ValidationError({index: [_("Each check needs a key.")]})
        unknown = set(entry) - {"key", "params"}
        if unknown:
            raise exceptions.ValidationError(
                {index: [_("Unknown attributes: %s.") % ", ".join(sorted(unknown))]}
            )
        key = entry["key"]
        check = get_administrative_check(key)
        if check is None:
            raise exceptions.ValidationError({index: [_("Unknown check: %s.") % key]})
        if key in seen:
            raise exceptions.ValidationError(
                {index: [_("The check %s is named twice.") % key]}
            )
        seen.add(key)
        try:
            params = check.validate_params(entry.get("params") or {})
        except exceptions.ValidationError as e:
            raise exceptions.ValidationError({index: {"params": e.detail}})
        normalized.append({"key": key, "params": params})
    return normalized


def run_administrative_checks(proposal, config) -> list[tuple[str, CheckResult]]:
    """Run the checks ``config`` (a call's ``administrative_checks``) names
    on ``proposal``, in its order: ``[(key, result), ...]``.

    A key no longer registered is skipped, as is a key named again. Every
    other entry gets a result, whatever is stored: an entry that is no
    ``{key, params}`` mapping, or whose parameters no longer validate, is a
    warning that the configuration is not valid (under ``entry_<index>``
    when it names no key); a check that raises is logged and a warning with
    a generic detail. Each check runs in its own savepoint, so a database
    error in one rolls back only its own work: one broken check never hides
    the others.
    """
    if config in (None, ""):
        return []
    entries = config if isinstance(config, list) else [config]
    proposal_uuid = getattr(proposal, "uuid", None)
    results = []
    seen = set()
    for index, entry in enumerate(entries):
        key = entry.get("key") if isinstance(entry, dict) else None
        if not isinstance(key, str):
            logger.warning(
                "Administrative check entry %s of the call of proposal %s "
                "names no check.",
                index,
                proposal_uuid,
            )
            results.append(
                (
                    f"entry_{index}",
                    CheckResult(
                        status=AdministrativeCheckStatuses.WARNING,
                        detail=str(ADMINISTRATIVE_CHECK_MISCONFIGURED),
                    ),
                )
            )
            continue
        check = get_administrative_check(key)
        if check is None or key in seen:
            continue
        seen.add(key)
        try:
            params = entry.get("params")
            if params is not None and not isinstance(params, dict):
                raise exceptions.ValidationError(_("Expected a mapping."))
            params = check.validate_params(params or {})
        except exceptions.ValidationError:
            logger.warning(
                "Administrative check %r of the call of proposal %s is not "
                "configured validly.",
                key,
                proposal_uuid,
            )
            results.append(
                (
                    key,
                    CheckResult(
                        status=AdministrativeCheckStatuses.WARNING,
                        detail=str(ADMINISTRATIVE_CHECK_MISCONFIGURED),
                    ),
                )
            )
            continue
        try:
            with transaction.atomic():
                result = check.run(proposal, params)
            if result.status not in AdministrativeCheckStatuses.SEVERITY:
                raise ValueError(f"Unknown status {result.status!r}.")
        except Exception:
            logger.exception(
                "Administrative check %r failed on proposal %s.",
                key,
                proposal_uuid,
            )
            result = CheckResult(
                status=AdministrativeCheckStatuses.WARNING,
                detail=str(ADMINISTRATIVE_CHECK_ERROR),
            )
        results.append((key, result))
    return results
