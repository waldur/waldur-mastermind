"""Call-level workflow notification rules: resolution and dispatch.

A ``CallWorkflowStepNotificationRule`` says *on this event, for this step,
mail this audience*. This module turns a rule into concrete users for a
concrete proposal, and is the single place the workflow engine calls when a
step changes status. Sending itself happens in ``tasks.notify_workflow_step_event``
after the surrounding transaction commits, so a rolled-back transition never
produces mail.
"""

import logging
from collections import defaultdict

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.media.validators import parse_email_list
from waldur_core.permissions import models as permissions_models
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.utils import get_users
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.proposal import (
    call_team,
    dry_run_context,
    managers,
    models,
    proposal_roles,
)
from waldur_mastermind.proposal.enums import (
    COMMON_NOTIFICATION_RULES,
    CONTRIBUTION_DECLINED_NOTIFICATION_RULES,
    PANEL_CHAIR_CONTRIBUTION_DECLINED_NOTIFICATION_RULES,
    PANEL_CHAIR_NOTIFICATION_RULES,
    REVIEW_CLOSED,
    ROLE_NAMING_RECIPIENTS,
    ContributorSources,
    ManagerMessageRecipients,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    RequestedOfferingStates,
    ResponsibleRoles,
    ReviewerPoolInvitationStatuses,
    StepContributionStatuses,
    parse_contributor_source,
)
from waldur_mastermind.proposal.permissions import (
    RESPONSIBLE_ROLE_TO_CALL_ROLE,
    offering_manager_user_ids_for_proposal,
    offering_team_user_ids_for_proposal,
    panel_chair_ids,
)

logger = logging.getLogger(__name__)


# Whether the applicant is kept out of a step's progress, and whether a rule's
# recipient is the applicant side; the rule model validates against them too.
is_internal_step = models.is_internal_step
is_applicant_recipient = models.is_applicant_recipient


def default_rules(call_step):
    """``(trigger, recipient, days_before)`` rules a new step starts with.

    Every step warns its completer and the call managers before it lapses
    and when it does; its kind adds its own (the applicant is reminded of a
    step that is theirs), and a panel step involves the panel chair. A step
    whose contributors are named people, other than assigned reviewers,
    tells the call managers, and a panel step's chair, of each contribution
    declined. By default the applicant is
    not told that evaluation is progressing; a manager can opt in with a
    step_started → applicant rule on the allocation decision.
    """
    rules = list(COMMON_NOTIFICATION_RULES)
    kind = call_step.kind_definition
    if kind:
        rules += kind.default_notification_rules
    declinable = (
        call_step.collects_contributions
        and not call_step.per_requested_offering
        # A reviewer sends back the review itself, which review_rejected
        # announces: their slot is never declined on its own.
        and call_step.contributor_source_kind != ContributorSources.ASSIGNED_REVIEWERS
    )
    if declinable:
        rules += CONTRIBUTION_DECLINED_NOTIFICATION_RULES
    if call_step.completer == ResponsibleRoles.PANEL_MEMBER:
        # The chair is the completer of a panel_chair step: its own
        # responsible_role rules address them already.
        rules += PANEL_CHAIR_NOTIFICATION_RULES
        if declinable:
            rules += PANEL_CHAIR_CONTRIBUTION_DECLINED_NOTIFICATION_RULES
    return rules


def seed_default_rules(call_step):
    """Create the default notification rules for a freshly created step."""
    for trigger, recipient, days_before in default_rules(call_step):
        models.CallWorkflowStepNotificationRule.objects.get_or_create(
            workflow_step=call_step,
            trigger=trigger,
            recipient=recipient,
            defaults={"days_before": days_before},
        )


def ledger_key(trigger, days_before=None):
    if trigger == NotificationRuleTriggers.DEADLINE_APPROACHING:
        return f"{trigger}:{days_before}"
    return trigger


def _call_offering_manager_roles(call):
    """The offering manager roles held on the offerings accepted into the
    call."""
    offering_ids = models.RequestedOffering.objects.filter(
        call=call, state=RequestedOfferingStates.ACCEPTED
    ).values_list("offering_id", flat=True)
    offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
    return permissions_models.UserRole.objects.filter(
        is_active=True,
        role__name=RoleEnum.OFFERING_MANAGER,
        content_type=offering_ct,
        object_id__in=offering_ids,
    )


def _call_offering_manager_users(call):
    """Managers of every offering accepted into the call.

    For the call manager's configuration view only, which answers "who could
    evaluate on this call". Mail about a proposal goes to that proposal's
    offering managers instead; see ``_responsible_role_users``.
    """
    user_ids = _call_offering_manager_roles(call).values_list("user_id", flat=True)
    return User.objects.filter(id__in=user_ids)


def call_offerings_by_manager(call):
    """``{user_id: [offering, ...]}``: the offerings accepted into the call
    that each of their managers manages, by name. Tells the call manager
    which provider stands behind each offering manager."""
    pairs = list(_call_offering_manager_roles(call).values_list("user_id", "object_id"))
    offerings = catalog_models.Offering.objects.filter(
        id__in={offering_id for _, offering_id in pairs}
    ).select_related("customer")
    offerings = {offering.id: offering for offering in offerings}
    result = defaultdict(list)
    for user_id, offering_id in pairs:
        if offering_id in offerings:
            result[user_id].append(offerings[offering_id])
    for user_offerings in result.values():
        user_offerings.sort(key=lambda offering: offering.name)
    return result


def _responsible_role_users(call_step, proposal=None):
    """Users holding the step's responsible role for ``proposal``.

    The applicant, offering-manager and evaluator roles are per proposal: the
    offering managers are those of the offerings the proposal requested, the
    evaluators those completing the step through its evaluator role
    (``proposal_roles.step_completers``: its lead alone on a lead-only step
    the role completes) -- the same set that may act on the step. Without a
    proposal they resolve to nobody.
    """
    role = call_step.completer
    call = call_step.call
    if not role:
        return User.objects.none()
    if role == ResponsibleRoles.APPLICANT:
        if proposal is None:
            return User.objects.none()
        return _applicant_users(proposal)
    if role == ResponsibleRoles.OFFERING_MANAGER:
        if proposal is None:
            return User.objects.none()
        return User.objects.filter(
            id__in=offering_manager_user_ids_for_proposal(proposal, call_step)
        )
    if role == ResponsibleRoles.PROPOSAL_ROLE:
        if proposal is None:
            return User.objects.none()
        return proposal_roles.step_completers(proposal, call_step)
    if role == ResponsibleRoles.PANEL_CHAIR:
        return User.objects.filter(id__in=panel_chair_ids(call, proposal))
    role_name = RESPONSIBLE_ROLE_TO_CALL_ROLE.get(role)
    if not role_name:
        return User.objects.none()
    users = call_team.role_holders(
        call, role_name, proposal.round if proposal is not None else None
    )
    if call_team.is_team_role(role_name):
        # Not one whose role waits for their expert contract.
        users = call_team.contracted(
            users, call, proposal.round if proposal is not None else None
        )
    if proposal is not None and role_name == RoleEnum.CALL_PANEL_MEMBER:
        # Only their own panel's, on a call keeping its panels to their own
        # proposals (``permissions.holds_call_role_on_proposal``).
        users = call_team.panel_readers(users, proposal)
    if proposal is not None and role_name != RoleEnum.CALL_MANAGER:
        # A conflict of interest with the proposal keeps a call role's
        # holder off it (``permissions.holds_call_role_on_proposal``).
        users = users.exclude(
            id__in=proposal_roles.users_with_recorded_conflicts(proposal)
        )
    if proposal is not None and role_name == RoleEnum.CALL_REVIEWER:
        # The reviewer role is the call's pool: of it, only the reviewers
        # holding work on the proposal act on its step.
        users = users.filter(
            id__in=[
                user.pk
                for user in users
                if managers.holds_reviewer_work(user, proposal)
            ]
        )
    return users


def step_completer_users(call_step, proposal):
    """Who completes ``call_step`` on ``proposal``: the holders of its
    completer role there, as the step's notifications address them."""
    return _responsible_role_users(call_step, proposal)


def _applicant_users(proposal, roles=()):
    """The applicant side of a proposal.

    Holders of ``roles`` on the proposal when given; otherwise everyone on
    its team now. An author removed from the team is no longer told.
    """
    if roles:
        ids = permissions_models.UserRole.objects.filter(
            scope=proposal, is_active=True, role__in=roles
        ).values_list("user_id", flat=True)
        return User.objects.filter(id__in=ids)
    return get_users(proposal)


applicant_users = _applicant_users


def _address_key(recipient) -> str:
    """A user or an address, as the address it is mailed at, case folded."""
    return str(getattr(recipient, "email", recipient) or "").lower()


def applicant_cc_users(proposal, addressed=()):
    """Who is copied on a mail to the applicant about ``proposal``.

    The holders of the proposal roles its call copies
    (``Call.applicant_cc_roles``) -- the principal investigator, the proposal
    administrators -- on the proposal's team now and mail-eligible, as users;
    then the proposal's contact emails, while its call asks for them
    (``Proposal.copied_contact_emails``), as addresses. None whose address is
    already among ``addressed`` (addresses or users), one per address, by
    address. Someone removed from the team is no longer copied; a contact
    address is copied whoever it belongs to.
    """
    seen = {_address_key(address) for address in addressed if _address_key(address)}
    result = []
    roles = proposal.round.call.applicant_cc_roles or []
    if roles:
        ids = permissions_models.UserRole.objects.filter(
            scope=proposal, is_active=True, role__name__in=roles
        ).values_list("user_id", flat=True)
        users = (
            User.objects.filter(id__in=ids, is_active=True)
            .exclude(email="")
            .exclude(notifications_enabled=False)
        )
        for user in sorted(users, key=lambda user: (user.email, user.id)):
            if user.email.lower() not in seen:
                seen.add(user.email.lower())
                result.append(user)
    for address in proposal.copied_contact_emails():
        if address.lower() not in seen:
            seen.add(address.lower())
            result.append(address)
    return result


def rule_extra_emails(rule, addressed=()):
    """The fixed addresses ``rule`` copies on every mail it sends
    (``CallWorkflowStepNotificationRule.extra_emails``), none already among
    ``addressed`` (addresses or users), once each."""
    seen = {_address_key(address) for address in addressed if _address_key(address)}
    result = []
    for address in parse_email_list(rule.extra_emails):
        if address.lower() not in seen:
            seen.add(address.lower())
            result.append(address)
    return result


def live_reviews(proposal):
    """The proposal's reviews that make their reviewer one: in review or
    submitted, not rejected (declined, expired or withdrawn)."""
    return proposal.review_set.exclude(reviewer__isnull=True).exclude(
        state=models.Review.States.REJECTED
    )


def manager_message_reviews(proposal):
    """The live reviews of ``proposal`` a call manager's message to its
    reviewers is sent for: one mail each, to its reviewer alone, linking to
    that review.

    The reviewers are resolved as for a notification rule addressing the
    assigned reviewers (``resolve_recipients``): nobody on the proposal's
    applicant team, nobody a conflict of interest with it stands against,
    mail-eligible addresses only.
    """
    reviewers = _mail_eligible(
        _assigned_reviewer_users(proposal)
        .exclude(id__in=proposal_roles.applicant_team_user_ids(proposal))
        .exclude(id__in=proposal_roles.users_with_recorded_conflicts(proposal))
    )
    return (
        live_reviews(proposal)
        .filter(reviewer__in=reviewers)
        .select_related("reviewer")
        .order_by("created", "id")
    )


def manager_message_recipients(proposal, recipients):
    """``(to, cc)`` of a call manager's message about ``proposal``: users,
    and the contact addresses copied.

    ``applicant``: the proposal's creator while still on its team, else its
    managers, copied as any mail to the applicant is
    (``applicant_cc_users``). ``team``: everyone on its team now. Mail-eligible users only,
    one account per address, by address; someone removed from the team is no
    longer told. The reviewers are written to one by one instead
    (``manager_message_reviews``).
    """
    team = _applicant_users(proposal)
    if recipients == ManagerMessageRecipients.TEAM:
        users = team
    else:
        creator = proposal.created_by
        users = team.filter(pk=creator.pk) if creator else team.none()
        if not users.exists():
            users = team.filter(
                id__in=get_users(proposal, role_name=RoleEnum.PROPOSAL_MANAGER).values(
                    "id"
                )
            )
    to = core_utils.one_per_address(
        users.filter(is_active=True)
        .exclude(email="")
        .exclude(notifications_enabled=False)
        .order_by("email", "id")
    )
    if not to or recipients == ManagerMessageRecipients.TEAM:
        return to, []
    return to, applicant_cc_users(proposal, to)


responsible_users = _responsible_role_users


def _offering_team_users(proposal):
    """Managers of the offerings the proposal involves now, the hosting
    entities: requested until the award is decided, awarded after it
    (``permissions.offering_ids_in_play``)."""
    return User.objects.filter(id__in=offering_team_user_ids_for_proposal(proposal))


def _assigned_reviewer_users(proposal):
    """The reviewers of the proposal's live reviews: a review cancelled,
    expired or rejected no longer makes its reviewer one."""
    reviewer_ids = live_reviews(proposal).values_list("reviewer_id", flat=True)
    return User.objects.filter(id__in=reviewer_ids)


def responsible_users_for_step(call_step):
    """Who will act on this step, for the call manager's configuration view.

    Includes offering managers of offerings the provider has accepted into
    the call (technical assessment): that acceptance is the working
    relationship that justifies showing provider staff to the call manager.
    """
    if call_step.completer == ResponsibleRoles.OFFERING_MANAGER:
        users = _call_offering_manager_users(call_step.call)
    else:
        users = _responsible_role_users(call_step)
    return users.filter(is_active=True).order_by("first_name", "last_name", "username")


def contributing_users_for_step(call_step):
    """Who the step's contributor source names on the call, for the call
    manager's configuration view.

    The holders of the call role it names; the reviewers who accepted to
    join the call's reviewer pool, of whom each proposal's reviewers are
    assigned; or the managers of the offerings accepted into the call. An
    evaluator role is held per proposal, so it names nobody here, and
    neither does a step without contributors.
    """
    try:
        source, parameter = parse_contributor_source(call_step.contributor_source)
    except ValueError:
        return User.objects.none()
    call = call_step.call
    if source == ContributorSources.REQUESTED_OFFERING_TEAM:
        users = _call_offering_manager_users(call)
    elif source == ContributorSources.ASSIGNED_REVIEWERS:
        users = User.objects.filter(
            reviewer_profile__pool_memberships__call=call,
            reviewer_profile__pool_memberships__invitation_status=(
                ReviewerPoolInvitationStatuses.ACCEPTED
            ),
        ).distinct()
    elif source == ContributorSources.CALL_ROLE:
        if parameter == ResponsibleRoles.PANEL_CHAIR:
            # Each round's seats too, on a call whose team is per round.
            ids = panel_chair_ids(call)
            for call_round in call.round_set.all():
                ids |= panel_chair_ids(call, round=call_round)
            users = User.objects.filter(id__in=ids)
        else:
            users = call_team.role_holders(
                call, proposal_roles.CONTRIBUTOR_CALL_ROLES[parameter]
            )
            if call_team.is_team_role(proposal_roles.CONTRIBUTOR_CALL_ROLES[parameter]):
                users = call_team.contracted(users, call)
    else:
        return User.objects.none()
    return users.filter(is_active=True).order_by("first_name", "last_name", "username")


def resolve_recipients(rule, proposal):
    """Users addressed by ``rule`` for ``proposal``, mail-eligible only.

    The applicant is never told of an internal step, whatever the rule says:
    a step's completer or kind may have changed since the rule was made.
    Every other audience is the evaluation's side: nobody on the proposal's
    applicant team is in it, whatever role they also hold on the call, nor
    anyone a conflict of interest with the proposal stands against but the
    call managers.
    """
    recipient = rule.recipient
    call_step = rule.workflow_step
    call = call_step.call
    if is_applicant_audience(rule, proposal):
        if is_internal_step(call_step):
            return User.objects.none()
        return _mail_eligible(
            _applicant_users(proposal, list(rule.notified_proposal_roles.all()))
        )
    if recipient == NotificationRuleRecipients.RESPONSIBLE_ROLE:
        users = _responsible_role_users(call_step, proposal)
    elif recipient == NotificationRuleRecipients.ASSIGNED_REVIEWERS:
        users = _assigned_reviewer_users(proposal)
    elif recipient == NotificationRuleRecipients.CALL_MANAGERS:
        users = call.call_managers
    elif recipient == NotificationRuleRecipients.ALL_POOL_REVIEWERS:
        call_round = proposal.round if proposal is not None else None
        users = call_team.contracted(
            call_team.role_holders(call, RoleEnum.CALL_REVIEWER, call_round),
            call,
            call_round,
        )
    elif recipient == NotificationRuleRecipients.PANEL_CHAIR:
        # The chair and the vice-chair; unset, the rule is simply inert.
        users = User.objects.filter(id__in=panel_chair_ids(call, proposal))
    elif recipient in ROLE_NAMING_RECIPIENTS:
        users = (
            proposal_roles.proposal_role_holders(
                proposal,
                rule.proposal_role_id,
                lead_only=recipient == NotificationRuleRecipients.PROPOSAL_ROLE_LEAD,
            )
            if rule.proposal_role_id
            else User.objects.none()
        )
    elif recipient == NotificationRuleRecipients.OFFERING_TEAMS:
        users = _offering_team_users(proposal)
    else:
        logger.warning("Unknown notification rule recipient %s", recipient)
        return User.objects.none()
    users = users.exclude(id__in=proposal_roles.applicant_team_user_ids(proposal))
    if not _addresses_call_managers(rule):
        users = users.exclude(
            id__in=proposal_roles.users_with_recorded_conflicts(proposal)
        )
    return _mail_eligible(users)


def _addresses_call_managers(rule):
    """Whether ``rule`` mails the call's managers, whom a conflict of
    interest does not keep off a proposal of their call."""
    if rule.recipient == NotificationRuleRecipients.CALL_MANAGERS:
        return True
    return (
        rule.recipient == NotificationRuleRecipients.RESPONSIBLE_ROLE
        and rule.workflow_step.completer == ResponsibleRoles.CALL_MANAGER
    )


def _mail_eligible(users):
    return (
        users.filter(is_active=True)
        .exclude(email="")
        .exclude(notifications_enabled=False)
    )


def is_applicant_audience(rule, proposal):
    """True when the mail goes to the applicant side and must stay status-only.

    Such a rule reaches the proposal roles it names (all of the team and the
    creator by default), every recipient in one message.
    """
    return is_applicant_recipient(rule.recipient, rule.workflow_step)


def enabled_rules(instance, trigger):
    """Enabled rules of this instance's call step matching the trigger."""
    return (
        models.CallWorkflowStepNotificationRule.objects.filter(
            workflow_step_id=instance.call_step_id,
            trigger=trigger,
            is_enabled=True,
        )
        .select_related("workflow_step", "workflow_step__call", "proposal_role")
        .prefetch_related("notified_proposal_roles")
    )


def dispatch_step_event(instance, trigger, occurrence=None):
    """Queue mail for ``trigger`` on ``instance`` once the transaction commits.

    Cheap no-op when the call has no enabled rule for the event, so the
    workflow engine can call it unconditionally. Status-change triggers are
    recorded in ``sent_notifications`` here (inside the caller's transaction)
    so a retried transition cannot double-send. An event that may happen on
    a step more than once (a request for changes, what happens to one
    contribution) is recorded per ``occurrence``.
    """
    if not enabled_rules(instance, trigger).exists():
        return
    key = ledger_key(trigger)
    if occurrence:
        key = f"{key}:{occurrence}"
    if key in instance.sent_notifications:
        return
    instance.sent_notifications = [*instance.sent_notifications, key]
    instance.save(update_fields=["sent_notifications"])

    collector = dry_run_context.current()
    if collector is not None:
        # A dry run renders the mail where the task would send it.
        collector.step_event(instance, trigger)
        return

    from waldur_mastermind.proposal import tasks

    instance_uuid = instance.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_workflow_step_event.delay(instance_uuid, trigger)
    )


def dispatch_contribution_submitted(contribution):
    """Queue the step's ``contribution_submitted`` mail for one contribution
    handed in: each submission is announced, a contribution handed in again
    after it was reopened included."""
    if contribution.status != StepContributionStatuses.SUBMITTED:
        return
    submitted_at = contribution.submitted_at
    occurrence = contribution.uuid.hex
    if submitted_at is not None:
        occurrence = f"{occurrence}:{int(submitted_at.timestamp() * 1000)}"
    dispatch_step_event(
        contribution.proposal_step,
        NotificationRuleTriggers.CONTRIBUTION_SUBMITTED,
        occurrence,
    )


def dispatch_contribution_declined(contribution):
    """Queue the step's ``contribution_declined`` mail for one contribution its
    contributor declined, once per decline: the step now needs someone else
    for it. A contribution the call's managers withdrew is not announced."""
    if contribution.status != StepContributionStatuses.DECLINED:
        return
    occurrence = (
        f"{contribution.uuid.hex}:{int(contribution.modified.timestamp() * 1000)}"
    )
    dispatch_step_event(
        contribution.proposal_step,
        NotificationRuleTriggers.CONTRIBUTION_DECLINED,
        occurrence,
    )


# What the mail about a request for changes tells of each event; a lapse is
# no rule trigger, only mail to the step's actor.
CHANGES_LAPSED = "changes_lapsed"


def dispatch_changes_submitted(closed):
    """Queue the mail about one submission of the changes asked of the
    applicant, which closed every request in ``closed``.

    Each step's notification rules fire for its own request; whom the
    requests concern is told once (``tasks.notify_changes_submitted``),
    naming every request that concerns them.
    """
    from waldur_mastermind.proposal import tasks

    for change_request in closed:
        dispatch_step_event(
            change_request.step_instance,
            NotificationRuleTriggers.CHANGES_SUBMITTED,
            change_request.uuid.hex,
        )
    collector = dry_run_context.current()
    if collector is not None:
        collector.changes_submitted(closed)
        return
    uuids = [change_request.uuid.hex for change_request in closed]
    transaction.on_commit(lambda: tasks.notify_changes_submitted.delay(uuids))


def dispatch_change_request(change_request, trigger):
    """Queue the mail about a request for changes once the transaction commits.

    Whom it concerns is always told (``tasks.notify_change_request``): the
    applicant team of the request, the step's actor of the changes
    submitted or lapsed, the contributor of a reopened contribution. The
    step's notification rules for ``trigger`` add whoever else the call
    wants told. ``trigger`` None is a lapse.
    """
    from waldur_mastermind.proposal import tasks

    if trigger is not None:
        dispatch_step_event(
            change_request.step_instance, trigger, change_request.uuid.hex
        )
    change_request_uuid = change_request.uuid.hex
    event = trigger or CHANGES_LAPSED
    collector = dry_run_context.current()
    if collector is not None:
        collector.change_request(change_request, event)
        return
    transaction.on_commit(
        lambda: tasks.notify_change_request.delay(change_request_uuid, event)
    )


def dispatch_approval(contribution, event, user_ids):
    """Queue the mail about approving ``contribution``
    (``enums.ApprovalEvents``) to the users ``user_ids``, once the
    transaction commits."""
    from waldur_mastermind.proposal import tasks

    user_ids = list(user_ids)
    collector = dry_run_context.current()
    if collector is not None:
        collector.mails(
            tasks.approval_mails(contribution, event, user_ids),
            event,
            contribution.proposal_step,
        )
        return
    contribution_uuid = contribution.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_contribution_approval.delay(
            contribution_uuid, event, user_ids
        )
    )


def dispatch_award_conditions(proposal):
    """Queue the mail with the conditions of ``proposal``'s award, once the
    transaction commits. Called where the award may be known: when it is
    decided, or at the publication of the round's results if held till then."""
    from waldur_mastermind.proposal import tasks

    collector = dry_run_context.current()
    if collector is not None:
        collector.mails(tasks.award_conditions_mails(proposal), "award_decided")
        return
    proposal_uuid = proposal.uuid.hex
    transaction.on_commit(lambda: tasks.notify_award_conditions.delay(proposal_uuid))


def dispatch_reviews_closed(reviews, instance):
    """Queue the mail telling the reviewers of ``reviews`` that the step
    ``instance`` was completed without them, once the transaction commits."""
    from waldur_mastermind.proposal import tasks

    if not reviews:
        return
    collector = dry_run_context.current()
    if collector is not None:
        collector.mails(
            tasks.reviews_closed_mails(reviews, instance), REVIEW_CLOSED, instance
        )
        return
    review_uuids = [review.uuid.hex for review in reviews]
    instance_uuid = instance.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_reviews_closed.delay(review_uuids, instance_uuid)
    )


def dispatch_role_assigned(assignment):
    """Queue the mail telling the holder of ``assignment`` of their new
    evaluator role, once the transaction commits: the mail a role assigned
    by hand sends, for one the workflow assigned itself."""
    from waldur_mastermind.proposal import tasks

    assignment_uuid = assignment.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_proposal_role_changed.delay(assignment_uuid, True)
    )
