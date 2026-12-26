import datetime
import logging
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from functools import partial

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy
from rest_framework import serializers

from waldur_core.checklist import copying as checklist_copying
from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.configuration import config
from waldur_core.core import utils as core_utils
from waldur_core.core.fields import StringUUID
from waldur_core.core.service_access import names_calls
from waldur_core.core.utils import get_system_robot
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.utils import get_users
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.option_registry import (
    OptionSchema,
    transform_option_values,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.queries import error_text as _error_text
from waldur_mastermind.marketplace.orders.queries import (
    order_problem,
    validate_orderable_limits,
)
from waldur_mastermind.marketplace.resources import resource_checks
from waldur_mastermind.matrix_chat import matrix_client
from waldur_mastermind.proposal import (
    activity,
    allocation_names,
    change_requests,
    dry_run_context,
    event_publishing,
    notification_rules,
    proposal_roles,
    step_discussions,
)
from waldur_mastermind.proposal import enums as proposal_enums
from waldur_mastermind.proposal import models as proposal_models
from waldur_mastermind.proposal.enums import (
    BULK_ROUND_INTERVAL_MONTHS,
    AllocationTimes,
    AssignmentItemStatuses,
    BulkRoundCadence,
    CallStates,
    ChangeRequestResolutions,
    OrderAuthors,
    ProposalDisclosureLevels,
    ProposalStates,
    RequestedOfferingStates,
    RoundLifecycleStates,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.managers import round_overlaps

logger = logging.getLogger(__name__)


def requested_months(
    requested_resource: proposal_models.RequestedResource
    | proposal_models.AwardedResource,
) -> int | None:
    """How many whole months the request (or award) asks for, or None.

    The length is the contract. ``attributes.end_date`` is the older form of the
    same answer, kept for requests written before the form asked for months, and
    measured from the day that request was created because that is the day its
    date was computed from. An award prefilled from such a request carries its
    date along, so it is measured from the request's creation too.
    """
    attributes = requested_resource.attributes or {}

    stored_length = attributes.get("prepaid_duration_months")
    if stored_length is not None:
        try:
            months = int(stored_length)
        except (TypeError, ValueError):
            months = 0
        if months > 0:
            return months
        logger.warning(
            "Requested resource %s carries an unusable subscription length %r; "
            "falling back to its end date.",
            requested_resource.uuid,
            stored_length,
        )

    if not attributes.get("end_date"):
        return None

    try:
        requested_end = marketplace_utils.parse_date(attributes["end_date"])
    except serializers.ValidationError:
        logger.warning(
            "Requested resource %s carries an unparseable end date %r; the "
            "allocated resource is left without one.",
            requested_resource.uuid,
            attributes["end_date"],
        )
        return None
    if requested_end is None:
        return None

    return core_utils.calculate_duration_months(
        _length_anchor(requested_resource), requested_end
    )


def _length_anchor(
    item: proposal_models.RequestedResource | proposal_models.AwardedResource,
) -> datetime.date:
    """The day a legacy ``end_date`` was computed from."""
    if (
        isinstance(item, proposal_models.AwardedResource)
        and item.requested_resource is not None
    ):
        return item.requested_resource.created.date()
    return item.created.date()


def _is_prepaid(
    requested_resource: proposal_models.RequestedResource
    | proposal_models.AwardedResource,
) -> bool:
    """Whether this request buys a subscription at all.

    The stored length means nothing on an offering with no prepaid component —
    only such an offering is bought by the month.
    """
    return requested_resource.requested_offering.offering.components.filter(
        is_prepaid=True
    ).exists()


def get_proposal_duration_months(proposal: proposal_models.Proposal) -> int | None:
    """The longest subscription the proposal asks for, in whole months.

    The project cannot end before its longest subscription does. Returns None
    when the proposal asks for no subscription at all — a call may accept
    prepaid and non-prepaid offerings side by side, and a proposal that requested
    only the latter has no length to derive anything from.
    """
    lengths = [
        months
        for requested_resource in proposal.requestedresource_set.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        ).select_related("requested_offering__offering")
        if _is_prepaid(requested_resource)
        and (months := requested_months(requested_resource)) is not None
    ]
    return max(lengths) if lengths else None


def get_awarded_duration_months(proposal: proposal_models.Proposal) -> int | None:
    """The longest subscription the proposal is awarded, in whole months.

    The counterpart of :func:`get_proposal_duration_months` for the award, which
    is what allocation provisions, so items the applicant declined do not
    count; None when nothing awarded is a subscription.
    """
    lengths = [
        months
        for awarded in proposal.awarded_resources.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        )
        .exclude(applicant_response=proposal_enums.AwardedItemResponses.DECLINED)
        .select_related("requested_offering__offering", "requested_resource")
        if _is_prepaid(awarded) and (months := requested_months(awarded)) is not None
    ]
    return max(lengths) if lengths else None


def _duration_months_to_provision(proposal: proposal_models.Proposal) -> int | None:
    """The award's longest subscription once there is one, else the request's."""
    if proposal.awarded_resources_prefilled_at is not None:
        return get_awarded_duration_months(proposal)
    return get_proposal_duration_months(proposal)


def chosen_duration_months(proposal: proposal_models.Proposal) -> int | None:
    """The project length chosen from the call's list, in months.

    The awarded one once the award exists, else the one the applicant asked
    for; None where the call offered no choice.
    """
    if proposal.awarded_resources_prefilled_at is not None:
        return proposal.awarded_duration_months
    return proposal.requested_duration_months


def allocation_start_date(
    proposal_round: proposal_models.Round,
) -> datetime.date | None:
    """The day allocation is scheduled for, where the call dates it forward.

    None for a call that allocates on decision: the project then starts the
    day it is created. ``Project.start_date`` is a DateField and the round's
    ``allocation_date`` a DateTimeField, hence the coercion.
    """
    # Allocation timing is a call-level policy on the allocation decision
    # step; the concrete date stays per-round.
    allocation_step = proposal_models.CallWorkflowStep.allocation_decision_for(
        proposal_round.call
    )
    allocation_time = (
        allocation_step.allocation_time
        if allocation_step
        else AllocationTimes.ON_DECISION
    )
    if allocation_time == AllocationTimes.FIXED_DATE and proposal_round.allocation_date:
        return proposal_round.allocation_date.date()
    return None


def max_prepaid_duration_months(
    call: proposal_models.Call,
    anchor: datetime.date,
    chosen_months: int | None = None,
) -> int | None:
    """The longest subscription, in whole months, the project's length admits.

    A call's fixed duration is the length of every project it awards, so a
    subscription requested under it may not outlast it. Months and days are
    only comparable once resolved against a date, so the answer depends on the
    anchor: the largest N with ``anchor + N months <= anchor + fixed days``.
    A length chosen from the call's list (``chosen_months``) caps it the same
    way, in its own unit. None when nothing fixes the length.
    """
    fixed_days = call.fixed_duration_in_days
    if not fixed_days:
        return chosen_months

    project_end = anchor + datetime.timedelta(days=fixed_days)
    months = 0
    while anchor + relativedelta(months=months + 1) <= project_end:
        months += 1
    return months if chosen_months is None else min(months, chosen_months)


def project_end_date(
    proposal: proposal_models.Proposal, start_date: datetime.date
) -> datetime.date | None:
    """When the allocated project should end, measured from its own start.

    The call's fixed duration is the length of every project it awards, so it
    decides whenever it is set — the subscriptions requested under it are
    bounded by it (see :func:`max_prepaid_duration_months`) and clamped to the
    project by :func:`_requested_end_date`. The longest subscription sets the
    length only for a call that fixes none. The two units are never converted
    into each other — a length in months and a length in days are only
    comparable once each has been resolved against a date, because a day count
    is true only relative to the anchor it was measured from.
    """
    fixed_days = proposal.round.call.fixed_duration_in_days
    if fixed_days:
        return start_date + datetime.timedelta(days=fixed_days)

    # A length chosen from the call's list is the project's, whatever the
    # subscriptions in it run for: they are capped by it when requested and
    # clamped to the project at allocation.
    chosen = chosen_duration_months(proposal)
    if chosen:
        return start_date + relativedelta(months=chosen)

    months = _duration_months_to_provision(proposal)
    if months is not None:
        return start_date + relativedelta(months=months)

    return None


def requested_duration_label(proposal: proposal_models.Proposal) -> str | None:
    """The project length as the applicant can be told it, unit included.

    In order of truthfulness: what was granted (once allocated), the call's
    fixed length, and the subscription the proposal asks for. Months
    and days are never converted into each other (see :func:`project_end_date`),
    so the unit travels with the number. None when nothing is known — the
    template drops the line rather than printing "None".
    """
    granted_days = granted_duration_in_days(proposal)
    if granted_days:
        return f"{granted_days} days"

    fixed_days = proposal.round.call.fixed_duration_in_days
    if fixed_days:
        return f"{fixed_days} days"

    # The applicant's own choice: the award may differ, but is not theirs to
    # read before it is granted, and once granted the line above answers.
    months = proposal.requested_duration_months or get_proposal_duration_months(
        proposal
    )
    if months:
        return "1 month" if months == 1 else f"{months} months"

    return None


def granted_duration_in_days(
    proposal: proposal_models.Proposal,
) -> int | None:
    """How long the granted project runs, in whole days.

    The counterpart of :func:`project_end_date`: that decides when the project
    ends, this reads the decision back so the applicant can be told.

    Deliberately what was *granted*, not what was asked for: the applicant is
    not asked for a length at all any more (the retired
    ``Proposal.duration_in_days`` recorded one), and the request's own length —
    a subscription in months — is resolved against a date at allocation.

    Returns None when there is nothing truthful to say — no project yet, or a
    project with no end date, which is a grant that does not expire. The
    template drops the line rather than printing a blank.
    """
    project = proposal.project
    if project is None or project.end_date is None:
        return None

    # The anchor allocation itself measured from: the project's own start where
    # it has one, otherwise the day it was created (allocate_proposal passes
    # `start_date or today` to project_end_date and stores start_date as-is).
    start_date = project.start_date or timezone.localdate(project.created)
    days = (project.end_date - start_date).days
    return days if days > 0 else None


def _requested_end_date(
    requested_resource: proposal_models.RequestedResource
    | proposal_models.AwardedResource,
    project: structure_models.Project,
    today: datetime.date,
) -> datetime.date | None:
    """The end date for the allocated resource, anchored on its project's start.

    A resource request names a length, not a date: the day the resource is
    granted is unknown while the proposal is being written and reviewed. Running
    the grant for that many months from the day allocation is scheduled for
    keeps both the period the applicant chose and the cost the reviewer priced,
    where an absolute date would quietly deliver a shorter grant and invoice less
    than the approved figure — and, once review outlasts the period, would have
    passed altogether, which ``resource_checks.clean_end_date`` rejects outright.

    Returns None when no period was requested, or when the anchored date breaks
    the offering's own termination rules — allocation must not fail over a date,
    so the resource is left open and the operator gets a warning.
    """
    months = requested_months(requested_resource)
    if months is None:
        return None

    # Measured from the day allocation is scheduled for, not from the day the
    # decision happened to be taken. A call that dates allocation forward would
    # otherwise spend the whole interval before the project even opens: a grant
    # approved in August and allocated in December expired in the following
    # August rather than the following December. What happens after that date —
    # the provider approving the order, the backend taking its time — eats into
    # the usable period without moving it.
    anchor = project.start_date or today
    end_date = anchor + relativedelta(months=months)

    # Clamped, not left to be rejected. ``resource_checks.clean_end_date`` raises when a
    # resource outlasts its project, and the handler below turns any rejection
    # into "no end date at all" — which bills a prepaid resource for a single
    # month. A resource that would outrun its project should be shortened to it,
    # not silently un-dated.
    if project.end_date and end_date > project.end_date:
        logger.info(
            "End date %s for requested resource %s is capped at the project's "
            "own end date %s.",
            end_date,
            requested_resource.uuid,
            project.end_date,
        )
        end_date = project.end_date

    offering = requested_resource.requested_offering.offering
    try:
        return resource_checks.clean_end_date(
            offering,
            today,
            end_date,
            # The offering's own termination offset is measured from the same
            # anchor the period is, or a date only N months from the project's
            # start reads as N months plus the wait before it. The marketplace's
            # own path says the same thing in resource_checks.clean_end_date_for_resource.
            start_date=project.start_date,
            project_end_date=project.end_date,
        )
    except serializers.ValidationError as exc:
        logger.warning(
            "End date %s for requested resource %s was rejected by offering %s "
            "(%s); the allocated resource is left without one, so prepaid "
            "components are charged for a single month.",
            end_date,
            requested_resource.uuid,
            offering.uuid,
            exc.detail,
        )
        return None


def resolve_order_author(proposal: proposal_models.Proposal, project):
    """Whose name the orders for this proposal's granted resources carry.

    The call review authorised the spend; this only decides who the resulting
    orders are attributed to. That matters because it is who the service desk
    talks to for an offering fulfilled by raising a helpdesk ticket, and who
    Waldur addresses its order mail to -- neither of which a robot can be.

    It grants nothing: the orders are still carried out with system authority
    (``marketplace_utils.get_order_processing_user``), and reading the ticket
    in Waldur still needs a role on the project.

    A configured choice has to land on somebody who can actually be reached,
    since being told about the order is the whole point of naming them; an
    unreachable one is skipped in favour of the applicant, and a proposal
    with no active applicant leaves the robot. The applicant is taken as they
    are -- they authored the proposal whether or not they have an address,
    and ``marketplace_support.resolve_issue_caller`` still finds somebody on
    the project to raise the ticket for.
    """
    call = proposal.round.call
    choice = call.order_author

    if choice == OrderAuthors.APPLICANT:
        author = proposal.created_by
    elif choice == OrderAuthors.SPECIFIC_USER:
        author = _reachable(call.order_author_user)
    elif choice == OrderAuthors.PROJECT_MANAGER:
        author = _first_reachable_holder(project, RoleEnum.PROJECT_MANAGER)
    elif choice == OrderAuthors.CALL_MANAGER:
        author = _first_reachable_holder(call, RoleEnum.CALL_MANAGER)
    else:
        author = None

    if author is not None and author.is_active:
        return author

    if choice != OrderAuthors.APPLICANT:
        # A call configured to attribute its orders somewhere specific and
        # then quietly not doing so is worth a line: shared mailboxes get
        # closed, and the fallback is invisible from the settings page.
        logger.warning(
            "Call %s attributes its orders to '%s', but nobody reachable "
            "holds it. Falling back to the applicant for proposal %s.",
            call.uuid.hex,
            choice,
            proposal.uuid.hex,
        )
        applicant = proposal.created_by
        if applicant is not None and applicant.is_active:
            return applicant

    logger.warning(
        "Proposal %s has no active applicant to attribute its orders to; "
        "they are recorded against the system robot.",
        proposal.uuid.hex,
    )
    return get_system_robot()


def _reachable(user):
    """The user, if they can be told about an order in their name, else None."""
    if user and user.is_active and user.email:
        return user
    return None


def _first_reachable_holder(scope, role_name):
    """First active holder of ``role_name`` on ``scope`` with an email, or None.

    Ordered by id so the pick is stable: a project with several managers must
    not attribute consecutive orders to different people. ``get_users`` reads
    through ``User.objects``, which already excludes deactivated accounts.
    """
    return get_users(scope, role_name).exclude(email="").order_by("id").first()


def prefill_awarded_resources(proposal: proposal_models.Proposal) -> None:
    """Start the award as a copy of the request, once per proposal.

    Each requested resource becomes an awarded item on the same call offering,
    with its limits, attributes and description, in the order the requests
    were made -- which is the order allocation numbers repeated offerings in.
    The plan is not copied: an item follows the call offering's plan, whatever
    it is at allocation, until the call manager picks another (see
    ``AwardedResource.effective_plan``). Items on offerings the provider has
    not accepted are copied too: the call manager may move them to one that
    is, and allocation skips whatever is left on them, exactly as it skips
    such requests.

    Idempotent, and only ever once: ``awarded_resources_prefilled_at`` records
    that the award exists, so an award the call manager emptied is not refilled
    from the request. The proposal row is locked while this runs so that two
    callers cannot both copy the request.
    """
    if proposal.awarded_resources_prefilled_at is not None:
        return
    with transaction.atomic():
        locked = proposal_models.Proposal.objects.select_for_update().get(
            pk=proposal.pk
        )
        if locked.awarded_resources_prefilled_at is not None:
            proposal.awarded_resources_prefilled_at = (
                locked.awarded_resources_prefilled_at
            )
            return
        requested_resources = proposal.requestedresource_set.select_related(
            "requested_offering"
        ).order_by("created", "id")
        proposal_models.AwardedResource.objects.bulk_create(
            [
                proposal_models.AwardedResource(
                    proposal=proposal,
                    requested_resource=requested,
                    requested_offering=requested.requested_offering,
                    attributes=requested.attributes,
                    limits=requested.limits,
                    description=requested.description,
                )
                for requested in requested_resources
            ]
        )
        proposal.awarded_resources_prefilled_at = timezone.now()
        # The length chosen from the call's list is awarded as requested
        # until the call manager picks another.
        proposal.awarded_duration_months = locked.requested_duration_months
        proposal_models.Proposal.objects.filter(pk=proposal.pk).update(
            awarded_resources_prefilled_at=proposal.awarded_resources_prefilled_at,
            awarded_duration_months=proposal.awarded_duration_months,
        )


def _purchase_order_source(
    awarded: proposal_models.AwardedResource,
) -> proposal_models.RequestedResource | None:
    """The request whose purchase order the awarded item's order carries.

    A purchase order authorises one provider's offering. It follows an item
    that stayed on the offering it was requested for, and is left behind when
    the call manager moves the item elsewhere or adds it: the other provider's
    own purchase-order gate then applies to the order.
    """
    requested = awarded.requested_resource
    if requested is None:
        return None
    if requested.requested_offering_id != awarded.requested_offering_id:
        return None
    return requested


def unorderable_requests(proposal) -> list[str]:
    """What is wrong with each of the proposal's requests no order could
    carry, one message per request, naming its offering.

    A request is held to the offering's components when it is written; a
    draft saved before that, or one whose offering changed its components
    since, is caught on submission. Requests on offerings the provider no
    longer accepts are left out, as allocation leaves them out.
    """
    messages = []
    for requested in (
        proposal.requestedresource_set.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        )
        .select_related("requested_offering__offering", "requested_offering__plan")
        .order_by("created", "id")
    ):
        requested_offering = requested.requested_offering
        try:
            validate_orderable_limits(
                requested.limits,
                requested_offering.offering,
                requested_offering.plan,
            )
        except serializers.ValidationError as error:
            messages.append(f"{requested_offering.offering.name}: {_error_text(error)}")
    return messages


def provision_problem(awarded: proposal_models.AwardedResource) -> str:
    """Why the order for an awarded item could not be placed, or ''.

    Allocation creates its resources and orders directly rather than through
    the order endpoint, so it holds the item to the rules for a new resource
    in ``marketplace.orders.queries.order_problem``: the offering still takes
    orders, its provider is neither blocked nor archived, the plan is not
    archived and the limits fit the offering's components. The provider may
    have changed any of these since the call took the offering in.
    """
    return order_problem(
        awarded.requested_offering.offering,
        awarded.effective_plan,
        awarded.limits or {},
    )


def unorderable_award(proposal: proposal_models.Proposal) -> str | None:
    """Why the limits of an item of the proposal's award could not be
    ordered, or None.

    Over the items allocation provisions. Only the limits are checked, as
    they do not change by themselves: a paused offering or a blocked provider
    may be back by allocation, and allocation reports it if not. An automatic
    decision leaves such an award to the call managers rather than accept a
    proposal whose project would be left without the resource.

    Prefills the award when the proposal has none yet, as approving the
    decision would.
    """
    prefill_awarded_resources(proposal)
    problems = []
    for awarded in (
        proposal.awarded_resources.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        )
        .select_related(
            "requested_offering__offering", "requested_offering__plan", "plan"
        )
        .order_by("created", "id")
    ):
        offering = awarded.requested_offering.offering
        try:
            validate_orderable_limits(awarded.limits, offering, awarded.effective_plan)
        except serializers.ValidationError as error:
            problems.append(
                f"{offering.name} does not accept the limits: {_error_text(error)}"
            )
    return " ".join(problems) or None


def award_item_index(awarded: proposal_models.AwardedResource) -> int | None:
    """The number ``awarded`` carries among the items of its award on the same
    offering, as allocation numbers them; None when it is the only one.

    Lets an item ordered again outside allocation keep the name allocation
    would have given it.
    """
    siblings = list(
        awarded.proposal.awarded_resources.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED,
            requested_offering__offering=awarded.requested_offering.offering,
        )
        .exclude(applicant_response=proposal_enums.AwardedItemResponses.DECLINED)
        .order_by("created", "id")
        .values_list("pk", flat=True)
    )
    if len(siblings) < 2 or awarded.pk not in siblings:
        return None
    return siblings.index(awarded.pk) + 1


def _record_provision_problem(awarded: proposal_models.AwardedResource, problem):
    """Record on the awarded item why it is not ordered, and tell the people
    who manage the call, unless allocation is only being tried out."""
    awarded.provision_error = problem
    awarded.save(update_fields=["provision_error", "modified"])
    logger.warning(
        "Awarded item %s of proposal %s is not provisioned: %s",
        awarded.uuid,
        awarded.proposal.uuid,
        problem,
    )
    if dry_run_context.current() is not None:
        return
    # tasks imports this module; notification_rules defers the same import.
    from waldur_mastermind.proposal import tasks

    uuid_hex = awarded.uuid.hex
    transaction.on_commit(lambda: tasks.notify_award_provision_failed.delay(uuid_hex))


def provision_awarded_item(
    awarded: proposal_models.AwardedResource,
    project: structure_models.Project,
    *,
    order_author,
    consumer_reviewer,
    index=None,
    today=None,
):
    """Create the resource and order for one awarded item, or record on the
    item why it cannot be ordered. Returns the resource, or None."""
    problem = provision_problem(awarded)
    if problem:
        _record_provision_problem(awarded, problem)
        return None
    today = today or datetime.date.today()
    offering = awarded.requested_offering.offering
    with transaction.atomic():
        plan = awarded.effective_plan
        # Values requested before transforms were applied on request are
        # stored as an order would store them; others are kept.
        attributes = transform_option_values(
            OptionSchema.of_order(offering).options,
            awarded.attributes,
        )
        # Hand the purchase order to the order, so the approval gate in
        # marketplace.permissions is already satisfied. Without this the
        # applicant supplies it during the proposal and is asked again the
        # moment the allocation lands.
        purchase_order = _purchase_order_source(awarded)
        # Accepting the proposal *is* the consumer-side decision: the granted
        # project belongs to the call's managing organisation, so the person
        # who accepted it decides on that organisation's behalf. The review
        # is recorded up front rather than leaning on a staff creator to
        # bypass it -- unless a purchase order is still owed: that control
        # belongs to the provider, and the gate must be free to hold the order
        # at PENDING_CONSUMER. The call snapshots the requirement when the
        # offering is added, so one introduced later reaches existing calls
        # uncollected.
        # A refusal, such as a unique value another resource already holds,
        # is recorded on the item like any other problem: one item must not
        # stop the allocation of the rest.
        try:
            order = orders_services.place_order(
                project=project,
                offering=offering,
                plan=plan,
                attributes=attributes,
                limits=awarded.limits,
                actor=orders_services.OrderActor.system(consumer_reviewer),
                created_by=order_author,
                placed_automatically=True,
                consumer_reviewed_by=consumer_reviewer,
                request_comment=(
                    purchase_order.purchase_order_reference or None
                    if purchase_order is not None
                    else None
                ),
                attachment=(
                    purchase_order.attachment.name
                    if purchase_order is not None and purchase_order.attachment
                    else None
                ),
                resource_name=allocation_names.allocated_resource_name(
                    project,
                    offering,
                    plan=plan,
                    attributes=attributes,
                    index=index,
                ),
                # Before pricing: the prepaid multiplier in Plan.get_estimate and
                # in the invoice item builder both read it, so a six-month grant
                # would otherwise be priced and billed as one month.
                end_date=_requested_end_date(awarded, project, today),
                # The award decided what is ordered; allocation must not fail over
                # what a person ordering would be asked.
                skip=orders_services.OrderCheckSkip.DECIDED_ELSEWHERE,
            )
        except serializers.ValidationError as error:
            _record_provision_problem(awarded, orders_services.refusal_text(error))
            return None
        resource = order.resource

        awarded.resource = resource
        awarded.provision_error = ""
        awarded.save(update_fields=["resource", "provision_error", "modified"])
        # The request keeps pointing at the resource that fulfils it, as it
        # always has; nothing else on it changes.
        if awarded.requested_resource is not None:
            awarded.requested_resource.resource = resource
            awarded.requested_resource.save(update_fields=["resource", "modified"])

        # No second approval here: order.save() above has already fired
        # notify_approvers_when_order_is_created, and that handler owns the
        # routing to provider review, PENDING_PROJECT or EXECUTING.
        # Approving again raised TransitionNotAllowed on orders the handler
        # had taken to EXECUTING, and queued a duplicate provider
        # notification for the rest.
        logger.info(
            "Order %s allocated from proposal %s is %s.",
            order.uuid,
            awarded.proposal.uuid,
            dict(OrderStates.choices).get(order.state, order.state),
        )
    return resource


def decided_on_entry(proposal) -> bool:
    """Whether starting the proposal's evaluation also decided it: an
    automatic allocation decision in its first stage, with nothing before it
    that could hold it, accepted or rejected the proposal outright and the
    decision is not held for the round."""
    return (
        proposal.state in (ProposalStates.ACCEPTED, ProposalStates.REJECTED)
        and not proposal.decision_held
    )


def offerings_fulfilled_unattended(call) -> list[catalog_models.Offering]:
    """The call's accepted offerings on which an order placed by an
    allocation would be fulfilled with no person at the provider acting on
    it (``marketplace_utils.offering_orders_need_provider_action``).

    An automatic decision's allocation approves its orders on the consumer
    side as the system robot (``allocate_proposal``), so the orders are
    routed as the robot's: a staff user, whom a Remote offering's provider
    review lets through.
    """
    robot = get_system_robot()
    offerings = (
        catalog_models.Offering.objects.filter(
            requestedoffering__call=call,
            requestedoffering__state=RequestedOfferingStates.ACCEPTED,
        )
        .select_related("customer")
        .distinct()
        .order_by("name", "id")
    )
    return [
        offering
        for offering in offerings
        if not orders_utils.offering_orders_need_provider_action(offering, robot)
    ]


# An automatic decision relying on the provider fulfilment, on a call where
# that does not hold.
NO_OFFERING_TO_FULFIL = gettext_lazy(
    "An automatic allocation decision that relies on the provider fulfilling "
    "each order needs the call to have an accepted offering."
)
OFFERINGS_FULFILLED_UNATTENDED = gettext_lazy(
    "An automatic allocation decision that relies on the provider fulfilling "
    "each order needs every accepted offering to have its orders reviewed by "
    "the provider or fulfilled through a helpdesk ticket. Orders on these "
    "would be fulfilled with nobody at the provider acting on them: "
    "%(offerings)s."
)


def provider_fulfilment_refusal(call) -> str | None:
    """Why the provider fulfilment cannot stand in for a step that rejects
    an unsuitable proposal before an automatic decision on ``call``, or None
    when a person at the provider acts on every order an award places."""
    if not call.requestedoffering_set.filter(
        state=RequestedOfferingStates.ACCEPTED
    ).exists():
        return str(NO_OFFERING_TO_FULFIL)
    unattended = offerings_fulfilled_unattended(call)
    if unattended:
        return str(OFFERINGS_FULFILLED_UNATTENDED) % {
            "offerings": ", ".join(offering.name for offering in unattended)
        }
    return None


def allocate_proposal(proposal: proposal_models.Proposal, approved_by=None):
    # Idempotency guard: a proposal is provisioned exactly once. Without this a
    # second allocation (e.g. re-driving the workflow, or a stale caller) would
    # create a duplicate project + resources + orders. The workflow terminal
    # already checks project_id, but the guard belongs here so no caller can
    # double-provision.
    if proposal.project is not None:
        logger.info(
            "Proposal %s is already allocated to project %s; skipping.",
            proposal.uuid,
            proposal.project,
        )
        return
    # What is provisioned is the award. A proposal that reaches allocation
    # without one -- its decision predates awards, or the step was never
    # activated through the workflow -- gets one copied from its request now,
    # which provisions exactly what was requested.
    prefill_awarded_resources(proposal)
    proposal_round = proposal.round
    start_date = allocation_start_date(proposal_round)

    # The project runs for the call's fixed duration, or, for a call that fixes
    # none, for as long as the longest subscription it holds. Measured from the
    # project's own start so that a call which
    # dates allocation forward does not spend the period before it opens.
    # One reading of the clock for the whole allocation: the project and every
    # resource in it must be measured from the same day, or a run that crosses
    # midnight leaves a resource outlasting its own project.
    today = datetime.date.today()
    # The call's project_name_template, or "<call> - <round start> - <name>".
    project_name = allocation_names.allocated_project_name(proposal, today)
    # The call's project_description_template, or no description.
    project_description = allocation_names.allocated_project_description(
        proposal, today
    )
    end_date = project_end_date(proposal, start_date or today)

    project = structure_models.Project.objects.create(
        customer=proposal_round.call.manager.customer,
        name=project_name,
        description=project_description,
        start_date=start_date,
        end_date=end_date,
    )

    if start_date:
        logger.info(
            f"Field start_date of {project} has been changed to {proposal.round.allocation_date}."
        )
    if end_date:
        logger.info(
            "Project %s ends on %s, derived from %s.",
            project,
            end_date,
            "the call's fixed duration"
            if proposal_round.call.fixed_duration_in_days
            else "the awarded duration"
            if chosen_duration_months(proposal)
            else "the longest awarded subscription",
        )

    proposal.project = project
    if approved_by is not None:
        proposal.approved_by = approved_by
    proposal.save()

    # An item on an offering the call no longer has accepted is not
    # provisioned; it says why rather than staying without a resource.
    proposal.awarded_resources.exclude(
        requested_offering__state=RequestedOfferingStates.ACCEPTED
    ).update(
        provision_error=(
            "The offering no longer takes part in the call, so nothing was "
            "ordered on it."
        )
    )
    # Oldest first, so repeated offerings are numbered in the order requested:
    # the prefill copies the request in that order, and items the call manager
    # added come after it.
    # What the applicant declined in accepting the award is not ordered.
    awarded_resources = list(
        proposal.awarded_resources.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        )
        .exclude(applicant_response=proposal_enums.AwardedItemResponses.DECLINED)
        .select_related(
            "requested_offering__offering",
            "requested_offering__plan",
            "requested_resource",
            "plan",
        )
        .order_by("created", "id")
    )
    # Model instances hash and compare by primary key.
    offering_counts = Counter(
        awarded.requested_offering.offering for awarded in awarded_resources
    )
    offering_seen = Counter()

    for mapping in proposal.round.call.proposalprojectrolemapping_set.all():  # type: ignore
        users = get_users(proposal, mapping.proposal_role.name)
        for user in users:
            if mapping.project_role:
                project.add_user_or_skip(user, mapping.project_role)
            else:
                continue

    # Resolved once for the whole allocation: every order the call places
    # carries the same author, and the roles it reads were assigned just above.
    order_author = resolve_order_author(proposal, project)
    # Whoever approved the award -- the allocation decision's completer, never
    # the applicant answering it -- decided on behalf of the call's managing
    # organisation, which owns the granted project, so they are the consumer
    # reviewer. An automatic decision passes the robot, as it does for
    # Proposal.approved_by.
    consumer_reviewer = approved_by or get_system_robot()

    for awarded in awarded_resources:
        offering = awarded.requested_offering.offering
        offering_seen[offering] += 1
        index = offering_seen[offering] if offering_counts[offering] > 1 else None
        provision_awarded_item(
            awarded,
            project,
            order_author=order_author,
            consumer_reviewer=consumer_reviewer,
            index=index,
            today=today,
        )


def next_round_for_drafts(
    call_round: proposal_models.Round,
) -> proposal_models.Round | None:
    """The round a draft of ``call_round`` moves on to at its cut-off, if any.

    The earliest round of the same call that has not ended and either starts
    at or after ``call_round``'s cut-off or is open now. None when the call
    does not carry drafts over, is not active, or has no such round -- the
    draft is then cancelled.
    """
    call = call_round.call
    if not call.carry_over_drafts or call.state != CallStates.ACTIVE:
        return None
    now = timezone.now()
    return (
        call.round_set.exclude(pk=call_round.pk)
        # A round without a cut-off has not ended and takes drafts too.
        .filter(Q(cutoff_time__gt=now) | Q(cutoff_time__isnull=True))
        .filter(Q(start_time__gte=call_round.cutoff_time) | Q(start_time__lte=now))
        .order_by("start_time", "id")
        .first()
    )


def carry_over_drafts(
    call_round: proposal_models.Round,
    announce: Callable[[list, proposal_models.Round], None] | None = None,
) -> list[proposal_models.Proposal]:
    """Move the drafts of an ended round to the call's next round.

    Returns the drafts moved, with ``round`` already pointing at the new round.
    Nothing moves when there is no next round; the caller cancels what is left.
    Content, team, documents and requested resources all hang off the proposal
    (and requested offerings off the call), so the round is the only thing
    that changes -- the slug too stays as it is.

    ``announce(moved, call_round)`` runs in the same transaction as the move
    and its events, so a failure anywhere leaves every draft where it was and
    nobody told: the drafts are either moved and announced, or not moved.
    """
    target = next_round_for_drafts(call_round)
    if target is None:
        return []

    # Same lock as the cancellation below: a concurrent submit, a second sweep
    # or a close holding a draft wins, and the row is re-checked against the
    # filter once the lock is ours, so no draft is moved twice or moved after
    # it was submitted or cancelled.
    with transaction.atomic():
        drafts = list(
            call_round.proposal_set.select_for_update(of=("self",))
            .filter(state=ProposalStates.DRAFT)
            .select_related("round__call__manager__customer")
            # One lock order for every multi-row lock on proposals.
            .order_by("pk")
        )
        # State is unchanged, so no post_save consumer has anything to say
        # about the move; the caller announces it.
        proposal_models.Proposal.objects.filter(
            pk__in=[proposal.pk for proposal in drafts]
        ).update(round=target, modified=timezone.now())
        for proposal in drafts:
            proposal.round = target

        for proposal in drafts:
            # Placeholders, not an f-string: emit() formats the message with
            # the context, and a proposal name is free text that may hold
            # braces.
            event_logger.emit(
                "Draft proposal {proposal_name} has been moved from "
                "{previous_round_name} to {round_name}.",
                event_type=EventType.PROPOSAL_DRAFT_CARRIED_OVER,
                event_context={
                    "proposal": proposal,
                    "previous_round_name": call_round.name,
                    "round_name": target.name,
                },
                scopes=[proposal],
            )
        if announce is not None:
            announce(drafts, call_round)
    return drafts


def process_closed_round(
    call_round: proposal_models.Round,
    announce: Callable[[list, proposal_models.Round], None] | None = None,
) -> list[proposal_models.Proposal]:
    """Process a closed round: move its drafts on, or cancel them.

    Returns the drafts moved to the call's next round; ``announce`` tells
    their applicants, see ``carry_over_drafts``.
    """
    moved = carry_over_drafts(call_round, announce=announce)

    # Lock the drafts while reading them, so the proposals announced are exactly
    # the rows updated: a concurrent submit holds the same row lock, and if it
    # wins the draft is no longer selected here — no bogus draft → canceled.
    # of=("self",) keeps the lock off the joined call and customer rows.
    with transaction.atomic():
        drafts = list(
            call_round.proposal_set.select_for_update(of=("self",))
            .filter(state=ProposalStates.DRAFT)
            .select_related("round__call__manager__customer")
            .order_by("pk")
        )
        # A bulk update skips post_save, so announce each cancellation explicitly.
        proposal_models.Proposal.objects.filter(
            pk__in=[proposal.pk for proposal in drafts]
        ).update(state=ProposalStates.CANCELED)
        for proposal in drafts:
            proposal.state = ProposalStates.CANCELED

    # Announced outside the lock. The rows are committed as canceled by now, so
    # the announcement is accurate either way, and the dispatcher's per-proposal
    # consumer matching no longer runs while every draft is held FOR UPDATE --
    # which is exactly the submit this lock exists to serialise against.
    # Everything the payloads read is covered by the select_related above, so
    # nothing is re-fetched here. ATOMIC_REQUESTS is off, so the block above is
    # the outermost transaction and leaving it really does release the locks;
    # under a future outer transaction this stays correct, just no longer shorter.
    event_publishing.publish_proposal_state_changes(
        (proposal, ProposalStates.DRAFT) for proposal in drafts
    )
    # On each draft's own feed too, so its team reads why it is gone.
    with activity.without_actor():
        for proposal in drafts:
            event_logger.emit(
                "Draft proposal {proposal_name} was canceled: its round "
                "{round_name} closed before it was submitted.",
                event_type=EventType.PROPOSAL_CANCELED,
                event_context={
                    "proposal": proposal,
                    "round_name": proposal.round.name,
                },
                scopes=[proposal],
            )
    return moved


# The events ``emit_round_event`` files on a call.
ROUND_EVENT_TYPES = (
    EventType.ROUND_ALLOCATED_IN_SUBMISSION_ORDER,
    EventType.ROUND_CLOSED,
    EventType.ROUND_DECISION_STARTED,
    EventType.ROUND_EVALUATION_STARTED,
    EventType.ROUND_REPORT_REOPENED,
    EventType.ROUND_REPORT_SUBMITTED,
    EventType.ROUND_RESULTS_ADOPTED,
    EventType.ROUND_RESULTS_PUBLISHED,
    EventType.ROUND_STEP_OPENED,
    EventType.ROUND_UNDECIDED_PROPOSALS_REJECTED,
)


def emit_round_event(
    call_round: proposal_models.Round, message: str, event_type, **context
):
    """Log a round lifecycle transition against the call it belongs to.

    ``message`` is a template formatted with the context (``round_name``,
    ``call_name``, ``lifecycle_state``, and whatever ``context`` adds), never
    an f-string of names. Filed on the call alone, whose round events only
    its team reads (``permissions.call_team_ids``, which both the round
    events' guard and the call feed's row filter apply), never on its
    organisation's feed.
    """
    event_logger.emit(
        message,
        event_type=event_type,
        event_context={
            "call": call_round.call,
            "round_uuid": call_round.uuid.hex,
            "round_name": call_round.name,
            "lifecycle_state": call_round.lifecycle_state,
            **context,
        },
        scopes=[call_round.call],
    )


def start_round_evaluation(call_round: proposal_models.Round) -> bool:
    """Move a round whose cut-off has passed into ``evaluating``.

    A conditional update, so the sweep, a close and the evaluation-start task
    can all call it and exactly one of them records the transition. Returns
    whether this call did.
    """
    now = timezone.now()
    updated = proposal_models.Round.objects.filter(
        pk=call_round.pk, lifecycle_state__isnull=True, cutoff_time__lte=now
    ).update(lifecycle_state=RoundLifecycleStates.EVALUATING, evaluation_started_at=now)
    if not updated:
        return False
    call_round.lifecycle_state = RoundLifecycleStates.EVALUATING
    call_round.evaluation_started_at = now
    emit_round_event(
        call_round,
        "Evaluation of {round_name} of call {call_name} has started.",
        EventType.ROUND_EVALUATION_STARTED,
    )
    return True


def start_evaluation_of_ended_rounds() -> int:
    """Start the lifecycle of every round whose cut-off has passed."""
    ended = (
        proposal_models.Round.objects.filter(
            lifecycle_state__isnull=True, cutoff_time__lte=timezone.now()
        )
        # An archived call's rounds stay where they are.
        .exclude(call__state=CallStates.ARCHIVED)
        .select_related("call__manager__customer")
    )
    return sum(start_round_evaluation(call_round) for call_round in ended)


def get_proposal_review_counts(proposal: proposal_models.Proposal) -> dict:
    base_queryset = proposal_models.Review.objects.filter(proposal=proposal)

    submitted_reviews = base_queryset.filter(
        state=proposal_models.Review.States.SUBMITTED
    ).count()

    rejected_reviews = base_queryset.filter(
        state=proposal_models.Review.States.REJECTED
    ).count()

    pending_reviews = base_queryset.filter(
        state=proposal_models.Review.States.IN_REVIEW,
    ).count()

    return {
        "submitted_reviews": submitted_reviews,
        "rejected_reviews": rejected_reviews,
        "pending_reviews": pending_reviews,
    }


# Fields managed by Django or set explicitly during duplication.
_DUPLICATE_CALL_OVERRIDE_FIELDS = frozenset(
    {
        "id",
        "uuid",
        "slug",
        "name",
        "state",
        "created_by",
        "created",
        "modified",
        "image",
    }
)

# call/key are the upsert lookup keys; id/uuid/created/modified are
# identity/timestamp fields that must not be carried over from the source row.
# The evaluator roles a step names are the source call's: they are mapped onto
# the copies of those roles.
_DUPLICATE_WORKFLOW_STEP_OVERRIDE_FIELDS = frozenset(
    {
        "id",
        "uuid",
        "call",
        "call_id",
        "key",
        "created",
        "modified",
        "completer_proposal_role",
        "approved_by_step",
        "completer_proposal_role_id",
    }
)
_DUPLICATE_PROPOSAL_ROLE_OVERRIDE_FIELDS = frozenset(
    {"id", "uuid", "call", "call_id", "created", "modified"}
)

# Sections the user can include in or exclude from a duplicate. Each key maps
# to a default value; the API surface mirrors marketplace offering import.
DUPLICATE_CALL_SECTION_DEFAULTS: dict[str, bool] = {
    "copy_documents": True,
    "copy_offerings": True,
    "copy_rounds": True,
    "copy_workflow_steps": True,
    "copy_resource_templates": True,
    "copy_budgets": True,
    "copy_role_mappings": True,
    "copy_applicant_visibility_config": True,
    "copy_proposal_field_config": True,
    "copy_coi_configuration": True,
    "copy_matching_configuration": True,
    "copy_assignment_configuration": True,
    "copy_forms": False,
}


def form_name_without_call(name, call_name):
    """The name of the form ``name`` copies, when ``name`` is that of the
    copy an import or a duplication saved for the call ``call_name``; None
    otherwise."""
    match = re.fullmatch(rf"(.+) \({re.escape(call_name[:60])}(?:, \d+)?\)", name)
    return match.group(1) if match else None


def call_form_name(name, call):
    """``name`` followed by the call's name, as the call's own copy of a form
    is named, numbered when a form the call can use has that name already."""
    return checklist_copying.labelled_name(name, call.name, call.manager.customer_id)


def call_form_ids(call) -> set[int]:
    """The application form and the step forms ``call`` uses."""
    form_ids = {call.compliance_checklist_id}
    form_ids.update(call.workflow_steps.values_list("checklist_id", flat=True))
    return form_ids - {None}


def _copy_call_forms(form_ids, source, new_call):
    """Copies of the source call's forms ``form_ids`` for the new call, by the
    source form's pk. A form used more than once is copied once. The copies
    belong to the new call's organisation and are the new call's own. What a
    copied question reads of another form it reads of that form's copy, or of
    the form itself where the new call goes on using it."""
    copies = {}
    copied = checklist_copying.CopiedForms()
    for form in checklist_models.Checklist.objects.filter(
        pk__in=[pk for pk in form_ids if pk is not None]
    ).order_by("pk"):
        name = form_name_without_call(form.name, source.name) or form.name
        copy = checklist_copying.copy_checklist(
            form, call_form_name(name, new_call), copied=copied
        )
        copy.organization_id = new_call.manager.customer_id
        copy.save(update_fields=["organization"])
        proposal_models.CallOwnedForm.objects.create(call=new_call, checklist=copy)
        copies[form.pk] = copy
    # Every form of the source is copied with its workflow; without that the
    # new call has the default steps, whose forms are none of the source's.
    copied.relink(call_form_ids(new_call))
    return copies


APPLICATION_FORM_LOCKED_MESSAGE = gettext_lazy(
    "This call already has proposals, so its application form can no longer "
    "change. Duplicate the call to run a round with another form."
)


def _form_kept_elsewhere(call, checklist_id) -> bool:
    """Whether the form ``checklist_id``, which ``call`` stops applying with,
    must stay: it is not the call's own, another call uses it, or one of the
    call's workflow steps does. One that questions of other forms read stays
    too: see ``_replaces_form``."""
    from waldur_mastermind.proposal import permissions as proposal_permissions

    return (
        proposal_permissions.is_shared_form(call, checklist_id)
        or call.workflow_steps.filter(checklist_id=checklist_id).exists()
    )


FORM_CHANGED_MESSAGE = gettext_lazy(
    "The call's application form changed meanwhile. Reload and try again."
)


def _free_form_name(name, call, freed_id):
    """``name`` for a new form of ``call``, or, when a form the call can use
    has it already, ``name`` with the call's name, as the copies duplication
    and import make: two forms of one name would look alike in the pickers
    and make an import naming them ambiguous. ``freed_id`` is a form about to
    be deleted, whose name is free."""
    taken = (
        checklist_copying.usable_names(call.manager.customer_id)
        .filter(name=name)
        .exclude(pk=freed_id)
        .exists()
    )
    return call_form_name(name, call) if taken else name


def _read_after_replacing(previous_id, source) -> bool:
    """Whether other forms go on reading the form ``previous_id`` once a form
    made from ``source`` takes its place: not when that is its copy, which
    they read from then on (``_replaces_form``)."""
    if source is not None and source.pk == previous_id:
        return False
    return checklist_copying.outside_readers(previous_id).exists()


def _replaces_form(call, source, previous_id, copied) -> bool:
    """Whether the form ``previous_id`` can be deleted now that ``call`` uses
    a new form, made from ``source``, in its place.

    What the call's other forms read of it they read of the new form when
    that is its copy. Otherwise a form still read stays: with it would go the
    conditions on its answers, and the questions they hide would be shown to
    everyone. The call's checks then report them."""
    if (
        source is not None
        and source.pk == previous_id
        and previous_id not in call_form_ids(call)
    ):
        own_forms = proposal_models.CallOwnedForm.objects.filter(call=call)
        copied.repoint_readers(
            checklist_copying.outside_readers(previous_id).filter(
                checklist_id__in=own_forms.values("checklist_id")
            )
        )
    return not checklist_copying.outside_readers(previous_id).exists()


def _new_call_form(call, source, name, checklist_type):
    """A form of ``call``'s own of ``checklist_type`` named ``name``: a copy
    of the form ``source``, or a blank one when ``source`` is None. Returned
    with the ``CopiedForms`` that made it."""
    organization_id = call.manager.customer_id
    copied = checklist_copying.CopiedForms()
    if source is None:
        form = checklist_models.Checklist.objects.create(
            name=name, checklist_type=checklist_type, organization_id=organization_id
        )
    else:
        form = checklist_copying.copy_checklist(source, name, copied=copied)
        # A question may go on reading the forms this call uses, not those of
        # the call or template the source comes from.
        copied.relink(call_form_ids(call))
        form.organization_id = organization_id
        # A copy is of the kind it is made for, whatever its source was.
        form.checklist_type = checklist_type
        form.save(update_fields=["organization", "checklist_type"])
    proposal_models.CallOwnedForm.objects.create(call=call, checklist=form)
    return form, copied


@transaction.atomic
def start_application_form(call, source, name, replacing_id):
    """Give ``call`` an application form of its own named ``name``: a copy of
    the form ``source``, or a blank one when ``source`` is None.

    ``replacing_id`` is the form the request was checked against (None for
    none): if the call uses another one by now, nothing changes, so a form
    nobody agreed to replace is never deleted. The form replaced is deleted
    when it was the call's own and nothing else uses it, and only detached
    otherwise. Refused once the call has proposals.
    """
    call = proposal_models.Call.objects.select_for_update().get(pk=call.pk)
    if call.has_proposals():
        raise serializers.ValidationError(APPLICATION_FORM_LOCKED_MESSAGE)
    previous_id = call.compliance_checklist_id  # type: ignore
    if previous_id != replacing_id:
        raise serializers.ValidationError({"replacing": [FORM_CHANGED_MESSAGE]})
    # Only a form that goes frees its name; a shared one stays.
    deleting = (
        previous_id is not None
        and not _form_kept_elsewhere(call, previous_id)
        and not _read_after_replacing(previous_id, source)
    )
    name = _free_form_name(name, call, previous_id if deleting else None)
    form, copied = _new_call_form(
        call, source, name, checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
    )
    call.compliance_checklist = form
    call.save(update_fields=["compliance_checklist"])
    if previous_id is not None and (
        _replaces_form(call, source, previous_id, copied) and deleting
    ):
        checklist_models.Checklist.objects.filter(pk=previous_id).delete()
    return call


STEP_FORM_LOCKED_MESSAGE = gettext_lazy(
    "Proposals have reached this step and its form holds their answers; it "
    "can no longer change. Add a new step with the other form instead."
)

STEP_FORM_CHANGED_MESSAGE = gettext_lazy(
    "The step's form changed meanwhile. Reload and try again."
)


def reached_steps(steps):
    """The steps of ``steps`` (a CallWorkflowStep queryset) that proposals
    have reached. Answers are read through a step's current form, so such a
    step keeps it: swapping or dropping it would hide what was answered."""
    reached = proposal_models.ProposalWorkflowStepInstance.objects.exclude(
        status__in=(
            WorkflowStepInstanceStatuses.PENDING,
            WorkflowStepInstanceStatuses.SKIPPED,
        )
    )
    return steps.filter(pk__in=reached.values("call_step_id"))


def step_form_locked(step) -> bool:
    """Whether proposals have reached ``step``, so its form can no longer
    change."""
    return reached_steps(
        proposal_models.CallWorkflowStep.objects.filter(pk=step.pk)
    ).exists()


def step_form_kept_elsewhere(call, checklist_id, leaving) -> bool:
    """Whether the form ``checklist_id``, which the steps ``leaving`` (a
    CallWorkflowStep queryset) of ``call`` stop using, must stay: it is not
    the call's own, another call uses it, the call applies with it or
    another of its steps uses it, or it holds answers. Staff and
    the call's managers may fill a step's form before proposals reach the
    step, and deleting the form would delete those answers with it."""
    from waldur_mastermind.proposal import permissions as proposal_permissions

    return (
        proposal_permissions.is_shared_form(call, checklist_id)
        or call.compliance_checklist_id == checklist_id
        or call.workflow_steps.exclude(pk__in=leaving.values("pk"))
        .filter(checklist_id=checklist_id)
        .exists()
        or checklist_models.ChecklistCompletion.objects.filter(
            checklist_id=checklist_id
        ).exists()
    )


@transaction.atomic
def start_step_form(step, source, name, replacing_id):
    """Give the workflow step ``step`` a form of its call's own named
    ``name``: a copy of the form ``source``, or a blank one when ``source``
    is None.

    As ``start_application_form``: nothing changes if the step uses another
    form than ``replacing_id`` by now, and the form replaced is deleted only
    when it was the call's own, nothing else uses it and it holds no answers.
    Refused once proposals have reached the step.
    """
    # Only the step's row: the call and its organisation are read, not locked.
    step = (
        proposal_models.CallWorkflowStep.objects.select_for_update(of=("self",))
        .select_related("call__manager")
        .get(pk=step.pk)
    )
    if step_form_locked(step):
        raise serializers.ValidationError(STEP_FORM_LOCKED_MESSAGE)
    previous_id = step.checklist_id  # type: ignore
    if previous_id != replacing_id:
        raise serializers.ValidationError({"replacing": [STEP_FORM_CHANGED_MESSAGE]})
    call = step.call
    deleting = (
        previous_id is not None
        and not step_form_kept_elsewhere(
            call, previous_id, leaving=call.workflow_steps.filter(pk=step.pk)
        )
        and not _read_after_replacing(previous_id, source)
    )
    name = _free_form_name(name, call, previous_id if deleting else None)
    form, copied = _new_call_form(
        call, source, name, checklist_enums.ChecklistTypes.WORKFLOW_STEP
    )
    step.checklist = form
    step.save(update_fields=["checklist", "modified"])
    if previous_id is not None and (
        _replaces_form(call, source, previous_id, copied) and deleting
    ):
        checklist_models.Checklist.objects.filter(pk=previous_id).delete()
    return step


def _clone_concrete_fields(instance, exclude: frozenset[str]) -> dict:
    return {
        f.attname: getattr(instance, f.attname)
        for f in instance._meta.concrete_fields
        if f.name not in exclude and f.attname not in exclude
    }


def _prepare_clone(instance) -> None:
    """Reset id/pk/uuid on an instance so the next ``save()`` inserts a new row."""
    instance.pk = None
    instance.id = None
    if hasattr(instance, "uuid"):
        instance.uuid = StringUUID(uuid.uuid4().hex)


def replace_workflow_steps(
    call: proposal_models.Call, steps: list[tuple[str, dict]]
) -> list[proposal_models.CallWorkflowStep]:
    """Make ``steps`` -- ``(key, field values)`` pairs -- the call's workflow.

    For a call that has no proposals yet: a copy or an import into a freshly
    created call, which the post_save signal seeded with the default steps.
    A seeded step the new workflow names is updated in place, keeping its
    notification rules; one it does not name is removed; a new one gets its
    kind's default rules. Seeded orders are moved out of the way first so the
    rows can take theirs without tripping ``unique(call, order)``. Input
    steps are checked as the API checks them; ``DjangoValidationError`` when
    they do not hold.
    """
    keys = [key for key, _ in steps]
    call.workflow_steps.exclude(key__in=keys).delete()  # type: ignore
    existing = {step.key: step for step in call.workflow_steps.all()}  # type: ignore
    park_steps_out_of_the_way(
        existing.values(), [values.get("order") for _, values in steps]
    )
    result = []
    input_keys = {}
    approving_keys = {}
    for key, values in steps:
        created = key not in existing
        step = existing.get(key) or proposal_models.CallWorkflowStep(call=call, key=key)
        values = dict(values)
        # A many-to-many relation is set once the row exists.
        assigns_roles = values.pop("assigns_roles", None)
        # Input steps are named by key, and set once every step exists.
        input_keys[key] = values.pop("input_steps", None)
        if "approved_by_step" in values:
            approving_keys[key] = values.pop("approved_by_step")
        for field, value in values.items():
            setattr(step, field, value)
        step.save()
        if assigns_roles is not None:
            step.assigns_roles.set(assigns_roles)
        if created:
            notification_rules.seed_default_rules(step)
        result.append(step)
    by_key = {step.key: step for step in result}
    for step in result:
        keys = input_keys.get(step.key)
        if keys is not None:
            inputs = [by_key[k] for k in keys if k in by_key]
            proposal_models.CallWorkflowStep.check_input_steps(
                step.pk, call.pk, step.order, inputs, step.phase
            )
            step.input_steps.set(inputs)
        if step.key in approving_keys:
            step.approved_by_step = by_key.get(approving_keys[step.key])
            step.check_approval(step.input_steps.all())
            step.save(update_fields=["approved_by_step"])
    proposal_models.CallWorkflowStep.check_responses_decided(call.pk)
    proposal_models.CallWorkflowStep.check_stages_and_conditions(call.pk)
    return result


def park_steps_out_of_the_way(steps, incoming_orders) -> None:
    """Move ``steps`` past every order they or the incoming steps use.

    So incoming steps can take any order, and the steps parked here theirs,
    without two rows of the call ever sharing one.
    """
    steps = list(steps)
    orders = [step.order for step in steps] + [
        order for order in incoming_orders if isinstance(order, int)
    ]
    start = max(orders, default=0) + 1
    for index, step in enumerate(steps):
        proposal_models.CallWorkflowStep.objects.filter(pk=step.pk).update(
            order=start + index
        )


def _resolve_sections(overrides: dict[str, bool] | None) -> dict[str, bool]:
    sections = dict(DUPLICATE_CALL_SECTION_DEFAULTS)
    if overrides:
        sections.update({k: bool(v) for k, v in overrides.items() if k in sections})
    return sections


@transaction.atomic
def _copied_contributor_source(source, contributor_source, role_map):
    """``contributor_source`` of a source call's step, its evaluator role
    pointed at the copy of that role.

    A ``proposal_role:<id or uuid>`` source names the role by its identity,
    which the copy does not share.
    """
    try:
        kind, parameter = proposal_enums.parse_contributor_source(contributor_source)
    except ValueError:
        return contributor_source
    if kind != proposal_enums.ContributorSources.PROPOSAL_ROLE:
        return contributor_source
    role = proposal_roles.resolve_role(
        source, f"{proposal_roles.ROLE_REF_PREFIX}{parameter}"
    )
    copy = role_map.get(role.pk) if role is not None else None
    if copy is None:
        return contributor_source
    return f"{proposal_roles.ROLE_REF_PREFIX}{copy.pk}"


def duplicate_call(
    source: proposal_models.Call,
    new_name: str,
    created_by,
    sections: dict[str, bool] | None = None,
) -> proposal_models.Call:
    """Create a draft copy of ``source`` with the chosen configuration sections.

    ``sections`` is a mapping of `copy_*` flags (see
    ``DUPLICATE_CALL_SECTION_DEFAULTS``); missing keys default to ``True``.
    Proposals, reviews, team permissions, and reviewer-pool memberships are
    never copied regardless of options.
    """
    opts = _resolve_sections(sections)

    kwargs = _clone_concrete_fields(source, _DUPLICATE_CALL_OVERRIDE_FIELDS)
    new_call = proposal_models.Call.objects.create(
        name=new_name,
        state=CallStates.DRAFT,
        created_by=created_by,
        # The copy shares the stored logo by name, as it shares the documents.
        image=source.image.name or None,
        **kwargs,
    )

    # The panels are part of the call's own settings, like its name, and so
    # are the domains they cover; their people hold roles on the source call,
    # not on this one, and are not copied.
    for src_panel in source.panels.order_by("order", "id"):  # type: ignore
        panel = proposal_models.CallPanel.objects.create(
            call=new_call,
            key=src_panel.key,
            name=src_panel.name,
            description=src_panel.description,
            order=src_panel.order,
        )
        panel.science_domains.set(src_panel.science_domains.all())
        panel.science_sub_domains.set(src_panel.science_sub_domains.all())

    # The call's own copies of its forms, by the source form's pk: the step
    # forms with the steps, and the application form.
    form_copies = {}
    if opts["copy_forms"]:
        application_form_id = source.compliance_checklist_id  # type: ignore
        form_ids = {application_form_id}
        if opts["copy_workflow_steps"]:
            form_ids.update(
                source.workflow_steps.values_list("checklist_id", flat=True)  # type: ignore
            )
        if opts["copy_offerings"]:
            # The forms asked on each request go with the offerings.
            form_ids.update(
                source.requestedoffering_set.values_list(  # type: ignore
                    "request_checklist_id", flat=True
                )
            )
        form_copies = _copy_call_forms(form_ids, source, new_call)
        if application_form_id in form_copies:
            new_call.compliance_checklist = form_copies[application_form_id]
            new_call.save(update_fields=["compliance_checklist"])

    if opts["copy_documents"]:
        new_call.documents.set(source.documents.all())

    # RequestedOfferings: copy with state reset; build old→new map so dependent
    # CallResourceTemplate rows can remap their foreign key.
    requested_offering_map: dict[int, proposal_models.RequestedOffering] = {}
    # The rounds each source offering is limited to, by the source round's pk.
    offering_round_ids: dict[int, list[int]] = defaultdict(list)
    if opts["copy_offerings"]:
        links = proposal_models.RequestedOffering.rounds.through.objects.filter(
            requestedoffering__call=source
        ).values_list("requestedoffering_id", "round_id")
        for src_ro_id, round_id in links:
            offering_round_ids[src_ro_id].append(round_id)
        for src_ro in source.requestedoffering_set.all():  # type: ignore
            src_pk = src_ro.pk
            _prepare_clone(src_ro)
            src_ro.call = new_call
            src_ro.state = RequestedOfferingStates.REQUESTED
            src_ro.approved_by = None
            # The copy asks its own copy of the request form, when the forms
            # are copied; the source's otherwise.
            if src_ro.request_checklist_id in form_copies:
                src_ro.request_checklist = form_copies[src_ro.request_checklist_id]
            src_ro.save()
            requested_offering_map[src_pk] = src_ro

    round_map: dict[int, proposal_models.Round] = {}
    if opts["copy_rounds"]:
        for src_round in source.round_set.all():  # type: ignore
            src_pk = src_round.pk
            round_map[src_pk] = src_round
            _prepare_clone(src_round)
            src_round.slug = ""
            src_round.call = new_call
            src_round.reset_lifecycle()
            src_round.save()

    # An offering limited to some rounds stays limited to their copies.
    # Without the rounds the copy has none of them, and is open to every
    # round it gains.
    if opts["copy_rounds"]:
        for src_pk, round_ids in offering_round_ids.items():
            requested_offering_map[src_pk].rounds.set(
                [round_map[pk] for pk in round_ids]
            )

    if opts["copy_workflow_steps"]:
        # The evaluator roles go with the workflow whose steps assign them and
        # are completed by their holders.
        role_map = {
            src_role.pk: proposal_models.CallProposalRole.objects.create(
                call=new_call,
                **_clone_concrete_fields(
                    src_role, _DUPLICATE_PROPOSAL_ROLE_OVERRIDE_FIELDS
                ),
            )
            for src_role in source.proposal_roles.order_by("created", "id")  # type: ignore
        }
        replace_workflow_steps(
            new_call,
            [
                (
                    src_step.key,
                    {
                        **_clone_concrete_fields(
                            src_step, _DUPLICATE_WORKFLOW_STEP_OVERRIDE_FIELDS
                        ),
                        # A discussion is a Matrix room: while Matrix chat
                        # is disabled the copy has none, as an imported
                        # call has none.
                        "has_discussion": src_step.has_discussion
                        and matrix_client.is_enabled(),
                        "assigns_roles": [
                            role_map[role.pk] for role in src_step.assigns_roles.all()
                        ],
                        "completer_proposal_role": role_map.get(
                            src_step.completer_proposal_role_id
                        ),
                        "contributor_source": _copied_contributor_source(
                            source, src_step.contributor_source, role_map
                        ),
                        # Names an evaluator role the way a contributor
                        # source does.
                        "delegable_to": _copied_contributor_source(
                            source, src_step.delegable_to, role_map
                        ),
                        "input_steps": [
                            input_step.key for input_step in src_step.input_steps.all()
                        ],
                        "approved_by_step": (
                            src_step.approved_by_step.key
                            if src_step.approved_by_step
                            else None
                        ),
                        "checklist_id": (
                            form_copies[src_step.checklist_id].pk
                            if src_step.checklist_id in form_copies
                            else src_step.checklist_id
                        ),
                    },
                )
                for src_step in source.workflow_steps.order_by("order", "id")  # type: ignore
            ],
        )
        # The criteria a step's reviews are scored on, with their weights.
        new_steps = {step.key: step for step in new_call.workflow_steps.all()}  # type: ignore
        proposal_models.WorkflowCriterion.objects.bulk_create(
            proposal_models.WorkflowCriterion(
                workflow_step=new_steps[criterion.workflow_step.key],
                name=criterion.name,
                order=criterion.order,
                weight=criterion.weight,
            )
            for criterion in proposal_models.WorkflowCriterion.objects.filter(
                workflow_step__call=source
            ).select_related("workflow_step")
            if criterion.workflow_step.key in new_steps
        )

    # Resource templates depend on RequestedOffering FKs — only copy when the
    # parent offerings were copied too.
    if opts["copy_resource_templates"] and opts["copy_offerings"]:
        for src_template in source.resource_templates.all():  # type: ignore
            src_template.requested_offering = requested_offering_map[
                src_template.requested_offering_id
            ]
            _prepare_clone(src_template)
            src_template.call = new_call
            src_template.save()

    # What a proposal may request of each component is part of the call
    # offering: copied with it. The pools on those rules are copied with
    # copy_budgets: the call-wide ones always, a round's only with the
    # round, rather than widened to the whole call.
    if opts["copy_offerings"]:
        for src_rule in proposal_models.CallOfferingComponent.objects.filter(
            requested_offering__call=source
        ).prefetch_related("pools"):
            requested_offering = requested_offering_map.get(
                src_rule.requested_offering_id
            )
            if requested_offering is None:
                continue
            new_rule = proposal_models.CallOfferingComponent.objects.create(
                requested_offering=requested_offering,
                component_type=src_rule.component_type,
                min_per_proposal=src_rule.min_per_proposal,
                max_per_proposal=src_rule.max_per_proposal,
                default_amount=src_rule.default_amount,
                is_fixed=src_rule.is_fixed,
                created_by=created_by,
            )
            if not opts["copy_budgets"]:
                continue
            for src_pool in src_rule.pools.all():
                if src_pool.round_id is not None and src_pool.round_id not in round_map:
                    continue
                proposal_models.CallResourcePool.objects.create(
                    offering_component=new_rule,
                    round=round_map[src_pool.round_id]
                    if src_pool.round_id is not None
                    else None,
                    offered_total=src_pool.offered_total,
                    created_by=created_by,
                )

    # Who may review is part of the call's own settings, like its name.
    source_eligibility = proposal_models.CallReviewerEligibility.objects.filter(
        call=source
    ).first()
    if source_eligibility is not None:
        _prepare_clone(source_eligibility)
        source_eligibility.call = new_call
        source_eligibility.save()

    if opts["copy_role_mappings"]:
        # The source's mappings replace the defaults the new call was seeded with.
        new_call.proposalprojectrolemapping_set.all().delete()  # type: ignore
        for src_mapping in source.proposalprojectrolemapping_set.all():  # type: ignore
            _prepare_clone(src_mapping)
            src_mapping.call = new_call
            src_mapping.save()

    # Not part of the loop below: the new call already has a field config, seeded
    # by the post_save handler, so cloning the source row would collide on the
    # one-to-one constraint. Overwrite the seeded columns instead.
    if opts["copy_proposal_field_config"]:
        source_states = proposal_models.CallProposalFieldConfig.get_states_for_call(
            source
        )
        config_model = proposal_models.CallProposalFieldConfig
        defaults: dict[str, str | int | list[str] | None] = {
            config_model.column_for(field_name): state
            for field_name, state in source_states.items()
        }
        defaults["minimum_supporting_documents"] = (
            config_model.configured_minimum_supporting_documents(source)
        )
        defaults["supporting_documentation_types"] = (
            config_model.supporting_documentation_types_for_call(source)
        )
        defaults["supporting_documents_max_pdf_pages"] = (
            config_model.supporting_documents_max_pdf_pages_for_call(source)
        )
        config_model.objects.update_or_create(call=new_call, defaults=defaults)

    onetoone_targets = (
        ("copy_applicant_visibility_config", "applicant_visibility_config"),
        ("copy_coi_configuration", "coi_configuration"),
        ("copy_matching_configuration", "matching_configuration"),
        ("copy_assignment_configuration", "assignment_configuration"),
    )
    for flag, related_name in onetoone_targets:
        if not opts[flag]:
            continue
        try:
            src_config = getattr(source, related_name)
        except ObjectDoesNotExist:
            continue
        _prepare_clone(src_config)
        src_config.call = new_call
        src_config.save()

    _copy_notification_settings(source, new_call, created_by)
    _copy_notification_overrides(
        source, new_call, created_by, with_steps=opts["copy_workflow_steps"]
    )

    return new_call


def _copy_notification_settings(source, new_call, created_by) -> None:
    """The mails the source call switched off are off on the copy."""
    proposal_models.CallNotificationSetting.objects.bulk_create(
        proposal_models.CallNotificationSetting(
            call=new_call,
            mail_type=setting.mail_type,
            is_enabled=False,
            updated_by=created_by,
        )
        for setting in source.notification_settings.filter(is_enabled=False)
    )


def _copy_notification_overrides(source, new_call, created_by, with_steps) -> None:
    """The source call's own wording of its mail, as export and import carry
    it: the call's always, a step's only with the steps -- a copy without
    them has the default steps, which the wording was not written for."""
    steps = (
        {step.key: step for step in new_call.workflow_steps.all()}  # type: ignore
        if with_steps
        else {}
    )
    for src in source.notification_overrides.select_related("workflow_step"):  # type: ignore
        step = None
        if src.workflow_step_id:
            step = steps.get(src.workflow_step.key)
            if step is None:
                continue
        proposal_models.CallNotificationOverride.objects.create(
            call=new_call,
            mail_type=src.mail_type,
            variant=src.variant,
            workflow_step=step,
            subject=src.subject,
            body_text=src.body_text,
            body_html=src.body_html,
            enabled=src.enabled,
            updated_by=created_by,
        )


def _bulk_round_interval_months(validated_data: dict) -> int:
    cadence = validated_data["cadence"]
    if cadence == BulkRoundCadence.CUSTOM:
        return int(validated_data["custom_interval_months"])
    return BULK_ROUND_INTERVAL_MONTHS[cadence]


@transaction.atomic
def bulk_create_rounds(
    call: proposal_models.Call, validated_data: dict
) -> list[proposal_models.Round]:
    """Create ``number_of_rounds`` rounds on ``call`` spaced by ``cadence``.

    ``validated_data`` comes from
    :class:`BulkRoundCreateRequestSerializer`. The whole batch is atomic:
    a single overlap with an existing round aborts everything.
    """
    interval_months = _bulk_round_interval_months(validated_data)
    start_time: datetime.datetime = validated_data["start_time"]
    submission_window_days: int = validated_data["submission_window_days"]
    number_of_rounds: int = validated_data["number_of_rounds"]
    window = datetime.timedelta(days=submission_window_days)

    # Per-round fields shared across the whole batch.
    shared_kwargs = {
        k: v
        for k, v in validated_data.items()
        if k
        not in {
            "start_time",
            "cadence",
            "custom_interval_months",
            "submission_window_days",
            "number_of_rounds",
        }
    }
    # Mirror ProtectedRoundSerializer.create()'s fallback.
    shared_kwargs.setdefault("review_duration_in_days", config.PROPOSAL_REVIEW_DURATION)

    created: list[proposal_models.Round] = []
    for i in range(number_of_rounds):
        round_start = start_time + relativedelta(months=interval_months * i)
        round_cutoff = round_start + window

        # Overlap check against pre-existing rounds AND siblings created
        # earlier in this loop (those don't have IDs yet, so compare
        # against the in-memory list too).
        if round_overlaps(
            proposal_models.Round.objects.filter(call=call), round_start, round_cutoff
        ).exists() or any(
            r.start_time < round_cutoff
            and r.cutoff_time is not None
            and r.cutoff_time > round_start
            for r in created
        ):
            raise serializers.ValidationError(
                {
                    "start_time": (
                        f"Round {i + 1} ({round_start.date()} – "
                        f"{round_cutoff.date()}) overlaps with an existing "
                        f"round on this call."
                    )
                }
            )

        round_obj = proposal_models.Round.objects.create(
            call=call,
            start_time=round_start,
            cutoff_time=round_cutoff,
            **shared_kwargs,
        )
        created.append(round_obj)

    return created


def proposal_disclosure_for_reviewer(call: proposal_models.Call) -> str:
    """How much of a proposal the call reveals to a reviewer before acceptance.

    A call without a COI configuration discloses titles only, the same as the
    configuration's default.
    """
    try:
        return call.coi_configuration.invitation_proposal_disclosure
    except proposal_models.CallCOIConfiguration.DoesNotExist:
        return ProposalDisclosureLevels.TITLES_ONLY


def disclosed_proposal_fields(
    item: proposal_models.AssignmentItem, disclosure: str | None = None
) -> dict:
    """The proposal fields a reviewer may see for an assignment they have not
    accepted yet.

    The title (name, uuid and slug) is always shown. The summary is shown for
    ``titles_and_summaries`` and ``full_details``; ``full_details`` currently
    reveals nothing beyond the summary here, since the full proposal becomes
    readable through proposal access once the assignment is accepted.

    A COI-blocked item never carries more than its title, whatever the level:
    the reviewer was kept away from that proposal because of the conflict.
    ``proposal_summary`` is always present, empty when it is not disclosed.

    Pass ``disclosure`` to avoid resolving the call's level once per item.
    """
    proposal = item.proposal
    if disclosure is None:
        disclosure = proposal_disclosure_for_reviewer(item.batch.call)
    show_summary = item.status != AssignmentItemStatuses.COI_BLOCKED and (
        disclosure
        in (
            ProposalDisclosureLevels.TITLES_AND_SUMMARIES,
            ProposalDisclosureLevels.FULL_DETAILS,
        )
    )
    return {
        "proposal_uuid": proposal.uuid,
        "proposal_name": proposal.name,
        "proposal_slug": proposal.slug,
        "proposal_summary": (proposal.project_summary or "") if show_summary else "",
    }


# A proposal its applicant may still take back: submitted and not yet past the
# decision. Once an award awaits their answer, declining it is the way out.
WITHDRAWABLE_STATES = (ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW)


def withdraw_proposal(proposal, user, reason=""):
    """Take a submitted proposal out of evaluation at its applicant's request.

    Called with the proposal's row locked. The proposal is canceled; every
    step not yet completed is skipped, so nobody is left with a task on it;
    reviews still being written are closed as the expiry of a review closes
    them; review assignments not yet answered lapse. The call team is told by
    ``tasks.notify_call_managers_about_withdrawn_proposal``.
    """
    # Closed before the proposal is saved canceled, so they keep the closure
    # of a withdrawal rather than the one a decision gives
    # (``handlers.close_open_reviews_on_decision``).
    proposal.review_set.filter(state=proposal_models.Review.States.IN_REVIEW).update(
        state=proposal_models.Review.States.REJECTED
    )
    proposal_models.AssignmentItem.objects.filter(
        proposal=proposal, status=AssignmentItemStatuses.PENDING
    ).update(status=AssignmentItemStatuses.EXPIRED)
    proposal.state = ProposalStates.CANCELED
    proposal.current_step = None
    proposal.save(update_fields=["state", "current_step"])
    # Changes asked of the applicant, or of a contributor, are no longer wanted.
    change_requests.close_open_of_proposal(
        proposal, ChangeRequestResolutions.WITHDRAWN, user
    )
    # Work on its steps not yet handed in lapses with them, so no evaluator
    # or offering team is left holding a slot.
    proposal_models.StepContribution.objects.filter(
        proposal_step__proposal=proposal,
        status__in=(
            StepContributionStatuses.PENDING,
            StepContributionStatuses.ACCEPTED,
        ),
    ).update(status=StepContributionStatuses.EXPIRED)
    proposal.workflow_step_instances.filter(
        status__in=(
            WorkflowStepInstanceStatuses.PENDING,
            WorkflowStepInstanceStatuses.ACTIVE,
        )
    ).update(status=WorkflowStepInstanceStatuses.SKIPPED)
    # Saving the proposal closed its discussions, but the skipped steps sent
    # no signal: closed again now that they are, with the round's.
    step_discussions.close_proposal(proposal)
    message = (
        "Proposal {proposal_name} was withdrawn by {actor}."
        if names_calls()
        else "Access request {proposal_name} was withdrawn by {actor}."
    )
    event_logger.emit(
        message,
        event_type=EventType.PROPOSAL_CANCELED,
        event_context={
            "proposal": proposal,
            "actor": user.full_name or user.username,
            "reason": reason,
        },
        scopes=[proposal],
    )


def normalize_option_values(attributes, offering):
    """The requested option values as an order for them would store them.

    They are checked as at order creation (types, pattern), but not for
    required options, which a request may leave for later. Values of options
    with a transform are stored transformed, so the request, the award and the
    resource allocated from it carry what the order form previewed.
    """
    return orders_services.validate_deferred_order_options(offering, attributes)


def drop_offering_details(requests):
    """Remove what ``requests``, about to move to another call offering, hold
    for their present one: the purchase order, made out to its provider, and
    the answers to its questions. Called in a transaction."""
    rows = list(requests)
    pks = [row.pk for row in rows]
    checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(
            proposal_models.RequestedResource
        ),
        scope_object_id__in=pks,
    ).delete()
    proposal_models.RequestedResource.objects.filter(pk__in=pks).update(
        attachment=None, purchase_order_reference=""
    )
    for row in rows:
        if row.attachment:
            # Only once committed: a rollback keeps the row and its file.
            transaction.on_commit(
                partial(row.attachment.storage.delete, row.attachment.name)
            )


def template_request_values(template):
    """The limits and attributes a request made from ``template`` carries."""
    offering = template.requested_offering.offering
    return template.limits, normalize_option_values(template.attributes, offering)


def reviewer_orcid(user) -> str:
    """The ORCID on ``user``'s reviewer profile, "" without one."""
    orcid = (
        proposal_models.ReviewerProfile.objects.filter(user=user)
        .values_list("orcid_id", flat=True)
        .first()
    )
    return orcid or ""
