from typing import TYPE_CHECKING, cast

import django_filters
from django.db.models import Exists, Field, Model, OuterRef, Q
from django.utils import timezone
from django_filters.widgets import BooleanWidget

from waldur_core.core import filter_contributions
from waldur_core.core import filters as core_filters
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReviewStates as CoreReviewStates
from waldur_core.core.facets import Facet
from waldur_core.core.models import User
from waldur_core.logging import models as logging_models
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.proposal.enums import (
    POST_AWARD_PHASES,
    CallStates,
    PickApprovalStates,
    PostAwardStatuses,
    ProposalRunStates,
    ProposalStates,
    RequestedOfferingStates,
    ResponsibleRoles,
    ReviewerStandings,
    StepKinds,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
)

from . import call_team, models, proposal_roles, serializers, step_discussions
from . import permissions as proposal_permissions
from .managers import (
    assignment_batch_status_q,
    assignment_item_status_q,
    get_assigned_proposals,
    get_connected_call_organizers,
    get_connected_calls,
    get_contributed_proposals,
    get_offering_manager_proposals,
    get_reviewed_proposals,
    reviewer_pool_invitation_status_q,
    round_not_ended_q,
)

if TYPE_CHECKING:
    from waldur_core.core.views import UserRequest


def _choices(model: type[Model], field_name: str):
    """The choices of a field of ``model``."""
    return cast("Field", model._meta.get_field(field_name)).choices


class CallManagingOrganisationFilter(django_filters.FilterSet):
    customer = core_filters.URLFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="customer__uuid"
    )
    customer_keyword = django_filters.CharFilter(method="filter_customer_keyword")
    o = django_filters.OrderingFilter(fields=(("customer__name", "customer_name"),))

    class Meta:
        model = models.CallManagingOrganisation
        fields = []

    def filter_customer_keyword(self, queryset, name, value):
        return queryset.filter(
            Q(customer__name__icontains=value)
            | Q(customer__abbreviation__icontains=value)
            | Q(customer__native_name__icontains=value)
        )


class CallFilter(django_filters.FilterSet):
    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    customer = core_filters.URLFilter(
        view_name="customer-detail", field_name="manager__customer__uuid"
    )
    customer_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="manager__customer__uuid"
    )
    customer_keyword = django_filters.CharFilter(method="filter_customer_keyword")
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail", method="filter_offering_uuid"
    )
    open_for_offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        method="filter_open_for_offering_uuid",
        label="Calls the offering can be requested through right now",
    )
    state = django_filters.MultipleChoiceFilter(
        choices=CallStates.choices, distinct=False
    )
    o = django_filters.OrderingFilter(
        fields=("manager__customer__name", "created", "name")
    )
    has_active_round = django_filters.BooleanFilter(
        widget=BooleanWidget, method="filter_has_active_round"
    )
    name = django_filters.CharFilter(lookup_expr="icontains")
    offerings_provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", method="filter_offerings_provider_uuid"
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Part of the call's name, its slug or one of its rounds' slugs",
    )

    class Meta:
        model = models.Call
        fields = []

    def filter_query(self, queryset, name, value):
        value = value.strip()
        if not value or searches_its_own(self.request):
            return queryset
        # A round's name is built from its dates, so its slug is what can be
        # matched; through a subquery, as a join would list a call once per
        # matching round.
        return queryset.filter(
            Q(name__icontains=value)
            | Q(slug__icontains=value)
            | Exists(
                models.Round.objects.filter(call=OuterRef("pk"), slug__icontains=value)
            )
        )

    def filter_customer_keyword(self, queryset, name, value):
        return queryset.filter(
            Q(manager__customer__name__icontains=value)
            | Q(manager__customer__abbreviation__icontains=value)
            | Q(manager__customer__native_name__icontains=value)
        )

    def filter_has_active_round(self, queryset, name, value):
        if value:
            # An archived call is listed for its history, but its rounds take
            # no proposals, whatever their dates say.
            return (
                queryset.exclude(state=CallStates.ARCHIVED)
                .filter(round_not_ended_q("round"))
                .distinct()
            )
        return queryset

    def filter_offering_uuid(self, queryset, name, value):
        return queryset.filter(offerings__uuid=value).distinct()

    def filter_offerings_provider_uuid(self, queryset, name, value):
        # A subquery, not a join through the offerings: a call with two
        # offerings of the provider would be listed, and counted, twice. The
        # state filter's DISTINCT used to hide that when the two were combined.
        return queryset.filter(
            id__in=models.RequestedOffering.objects.filter(
                offering__customer__uuid=value
            ).values("call_id")
        )

    def filter_open_for_offering_uuid(self, queryset, name, value):
        """Calls a proposal for this offering can be submitted to right now.

        Narrower than ``offering_uuid``, which matches every call the offering was
        ever added to. Shares the predicate behind ``open_for_proposals``.
        """
        return queryset.filter(
            id__in=models.RequestedOffering.objects.call_ids_open_for_offering(value)
        )


class PublicCallFilter(CallFilter):
    """The public list holds active and archived calls only: a draft is its
    managers' to see, on their own list, so there is no draft to filter."""

    state = django_filters.MultipleChoiceFilter(
        choices=[
            (value, label)
            for value, label in CallStates.choices
            if value in (CallStates.ACTIVE, CallStates.ARCHIVED)
        ],
        distinct=False,
    )


def attributed_proposals(queryset, user, attributes=("username",)):
    """The proposals whose author ``user`` may know, by every one of
    ``attributes``.

    An evaluator from whom the call conceals the applicant's username does not
    learn who wrote them: a match on the author, or a count of them, would
    confirm it. A facet that also names the author asks for ``full_name`` too,
    which a call may conceal while it shows the username.
    """
    if not user or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        # Never solely an evaluator, so nothing is concealed from them.
        return queryset
    visibility = serializers.ApplicantVisibility(user)
    attributed = [
        proposal.pk
        for proposal in queryset.select_related("round__call")
        if not set(attributes) & (visibility.concealed_attributes(proposal) or set())
    ]
    return queryset.filter(pk__in=attributed)


def proposals_with_known_panel(queryset, user):
    """The proposals whose panel ``user`` may know, as the proposal payload
    shows it (``PanelVisibility``): never the reader's own team's, and to
    anyone outside the call team only a panel they may view."""
    if not user or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    visibility = serializers.PanelVisibility(user)
    known = [
        proposal.pk
        for proposal in queryset.select_related("round__call")
        if visibility.sees(proposal)
    ]
    return queryset.filter(pk__in=known)


def proposals_with_known_track(queryset, user):
    """The proposals whose evaluation track ``user`` may know, as the
    proposal payload shows it: never those they apply with, nor those they
    read a provider's part of."""
    if not user or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    return queryset.filter(
        pk__in=proposal_permissions.proposals_read_whole(user)
    ).exclude(pk__in=proposal_roles.applicant_team_proposal_ids(user))


def searches_its_own(request) -> bool:
    """Whether the request is for one object, whose actions may read ``query``
    as a search of their own (a proposal's role or reviewer candidates):
    the list's ``query`` must not narrow the object they look up."""
    view = getattr(request, "parser_context", {}).get("view")
    return bool(getattr(view, "detail", False))


def reviews_with_known_reviewer(queryset, user):
    """The reviews whose author ``user`` may know (``ReviewerVisibility``):
    not a blind review's to a fellow evaluator, nor any to the applicant side
    unless the call shows reviewers to submitters."""
    if not user or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    visibility = serializers.ReviewerVisibility(user)
    reviews = list(queryset.select_related("proposal__round__call"))
    # The applicant side in one query; the call team is asked once per call.
    visibility.know_applicant_teams({review.proposal_id for review in reviews})
    known = [review.pk for review in reviews if visibility.reveals_reviewer(review)]
    return queryset.filter(pk__in=known)


def round_names(uuids) -> dict:
    # A round's name is a property over its dates.
    return {
        round.uuid: round.name for round in models.Round.objects.filter(uuid__in=uuids)
    }


def applicant_names(uuids) -> dict:
    # Counted only where the viewer knows both (see the applicant facet). The
    # author of an old proposal may since have been deactivated.
    return {
        user.uuid: user.full_name or user.username
        for user in User.all_objects.filter(uuid__in=uuids)
    }


def reviewer_names(uuids) -> dict:
    # A review shows its reviewer's full name, never the username: without a
    # name the facet falls back to the uuid the review already carries.
    return {
        user.uuid: user.full_name for user in User.all_objects.filter(uuid__in=uuids)
    }


class ProposalFilter(django_filters.FilterSet):
    if TYPE_CHECKING:
        request: "UserRequest"  # The views that use the filter require sign-in.

    slug = django_filters.CharFilter(
        field_name="slug", lookup_expr="exact", label="Slug"
    )
    round = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="round__uuid"
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="round__uuid"
    )
    # distinct=False here and on every MultipleChoiceFilter of a column (or a
    # forward FK's column): the default wraps the whole list query, page and
    # count, in SELECT DISTINCT over every annotation, which removes no row
    # and took the proposal list from 0.3 s to 12 s. test_filter_distinct
    # guards it.
    state = django_filters.MultipleChoiceFilter(
        choices=ProposalStates.choices, distinct=False
    )
    # The key of a step of the proposal's call: each call names its own.
    workflow_step = core_filters.CharInFilter(
        field_name="current_step__step", label="Current workflow step"
    )
    name = django_filters.CharFilter(lookup_expr="icontains")
    # The ID is matched in part: proposals are referred to by it, often by
    # its tail alone ("202611-010").
    query = django_filters.CharFilter(
        method="filter_query", label="Part of the proposal's name or of its ID"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="round__call__uuid"
    )
    organization_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="round__call__manager__customer__uuid"
    )
    created_by_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", method="filter_created_by_uuid"
    )
    my_proposals = django_filters.BooleanFilter(
        method="filter_my_proposals",
        widget=BooleanWidget,
    )
    involved = django_filters.BooleanFilter(
        method="filter_involved",
        widget=BooleanWidget,
        label="Only proposals the current user takes part in, leaving out "
        "those read only through staff or support access",
    )
    evaluation_track = django_filters.CharFilter(
        method="filter_evaluation_track",
        label="Key of the evaluation track the proposal takes",
    )
    panel_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-protected-call-panels",
        method="filter_panel_uuid",
        label="Panel UUID",
    )
    science_domain_uuid = core_filters.RelatedUUIDFilter(
        view_name="science-domain-detail",
        method="filter_science_domain_uuid",
        label="Only proposals naming a science field in this domain",
    )
    science_sub_domain_uuid = core_filters.RelatedUUIDFilter(
        view_name="science-sub-domain-detail",
        method="filter_science_sub_domain_uuid",
        label="Only proposals naming this science sub-domain as one of their fields",
    )
    changes_requested = django_filters.BooleanFilter(
        method="filter_changes_requested",
        widget=BooleanWidget,
        label="Only proposals waiting on changes asked of their applicant",
    )
    as_role = django_filters.ChoiceFilter(
        choices=ResponsibleRoles.choices,
        method="filter_as_role",
        label="Only proposals the current user holds this role on",
    )
    post_award_status = django_filters.MultipleChoiceFilter(
        choices=PostAwardStatuses.choices,
        method="filter_post_award_status",
        label="Where an accepted proposal's extension or final report stands",
    )
    run_phase = django_filters.ChoiceFilter(
        choices=[
            choice
            for choice in WorkflowPhases.choices
            if choice[0] in POST_AWARD_PHASES
        ],
        method="filter_run_phase",
        label="Only proposals with a run of this phase",
    )
    run_state = django_filters.ChoiceFilter(
        choices=ProposalRunStates.choices,
        method="filter_run_state",
        label="Only proposals with a run in this state",
    )
    final_report_overdue = django_filters.BooleanFilter(
        method="filter_final_report_overdue",
        widget=BooleanWidget,
        label="Only proposals whose final report is past its due date",
    )
    o = django_filters.OrderingFilter(
        fields=(
            "round__call__name",
            "round__start_time",
            "round__cutoff_time",
            "state",
            "created",
            "slug",
        )
    )

    def filter_query(self, queryset, name, value):
        value = value.strip()
        if not value or searches_its_own(self.request):
            return queryset
        return queryset.filter(Q(name__icontains=value) | Q(slug__icontains=value))

    def filter_created_by_uuid(self, queryset, name, value):
        """Proposals created by the given user, among those whose author the
        viewer may know.

        An evaluator from whom the call conceals the applicant's username does
        not get those proposals back: a match would confirm who wrote them.
        They are left out rather than the request refused, because a refusal
        that depended on the matches would confirm the same thing.
        """
        return attributed_proposals(
            queryset.filter(created_by__uuid=value), self.request.user
        )

    def _run_readers_only(self, queryset, matching):
        """``matching`` narrowed to the proposals whose runs the user reads:
        a filter on runs must not tell a reviewer what followed an award
        (``permissions.user_can_view_runs``)."""
        user = self.request.user
        ids = queryset.filter(matching).values_list("pk", flat=True).distinct()
        if not (user.is_staff or user.is_support):
            ids = [
                proposal.pk
                for proposal in models.Proposal.objects.filter(
                    pk__in=list(ids)
                ).select_related("round__call")
                if proposal_permissions.user_can_view_runs(user, proposal)
            ]
        return queryset.filter(pk__in=list(ids))

    @staticmethod
    def _post_award_q(value):
        open_run = Exists(
            models.ProposalRun.objects.filter(
                proposal=OuterRef("pk"), state=ProposalRunStates.OPEN
            )
        )

        def open_of(phase):
            return Exists(
                models.ProposalRun.objects.filter(
                    proposal=OuterRef("pk"),
                    state=ProposalRunStates.OPEN,
                    phase=phase,
                )
            )

        at_applicant = Q(current_step__call_step__kind=StepKinds.APPLICANT_ACTION)
        accepted = Q(state=ProposalStates.ACCEPTED, completed_at__isnull=True)
        extension, closing = WorkflowPhases.EXTENSION, WorkflowPhases.CLOSING
        return {
            PostAwardStatuses.PROJECT_COMPLETED: Q(
                state=ProposalStates.ACCEPTED, completed_at__isnull=False
            ),
            PostAwardStatuses.PENDING_FINAL_REPORT: accepted
            & Q(open_of(closing))
            & at_applicant,
            PostAwardStatuses.FINAL_REPORT_SUBMITTED: accepted
            & Q(open_of(closing))
            & ~at_applicant,
            PostAwardStatuses.EXTENSION_REQUESTED: accepted
            & Q(open_of(extension))
            & at_applicant,
            PostAwardStatuses.EXTENSION_IN_ASSESSMENT: accepted
            & Q(open_of(extension))
            & Q(
                current_step__call_step__kind__in=(
                    StepKinds.ASSESSMENT,
                    StepKinds.ASSIGNMENT,
                )
            ),
            PostAwardStatuses.EXTENSION_PENDING_RESULTS: accepted
            & Q(open_of(extension))
            & Q(current_step__call_step__kind=StepKinds.DECISION),
            PostAwardStatuses.PROJECT_EXTENDED: accepted
            & ~Q(open_run)
            & Q(
                Exists(
                    models.ProposalRun.objects.filter(
                        proposal=OuterRef("pk"),
                        phase=extension,
                        state=ProposalRunStates.APPROVED,
                    )
                )
            ),
        }[value]

    def filter_post_award_status(self, queryset, name, value):
        if not value:
            return queryset
        matching = Q()
        for status in value:
            matching |= self._post_award_q(status)
        return self._run_readers_only(queryset, matching)

    def filter_run_phase(self, queryset, name, value):
        return self._run_readers_only(queryset, Q(runs__phase=value))

    def filter_run_state(self, queryset, name, value):
        return self._run_readers_only(queryset, Q(runs__state=value))

    def filter_final_report_overdue(self, queryset, name, value):
        overdue = Q(
            workflow_step_instances__run__phase=WorkflowPhases.CLOSING,
            workflow_step_instances__run__state=ProposalRunStates.OPEN,
            workflow_step_instances__call_step__kind=StepKinds.APPLICANT_ACTION,
            workflow_step_instances__status=WorkflowStepInstanceStatuses.ACTIVE,
            workflow_step_instances__deadline__lt=timezone.now(),
        )
        matching = self._run_readers_only(queryset, overdue)
        if value:
            return matching
        return queryset.exclude(pk__in=matching.values("pk"))

    def filter_changes_requested(self, queryset, name, value):
        waiting = Q(
            state=ProposalStates.IN_REVIEW,
            change_requests__closed_at__isnull=True,
            change_requests__contribution__isnull=True,
            change_requests__step_instance__status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        ids = queryset.filter(waiting).values("pk")
        if value:
            return queryset.filter(pk__in=ids)
        return queryset.exclude(pk__in=ids)

    def filter_my_proposals(self, queryset, name, value):
        """Filter to show only proposals created by the current user."""
        if not value:
            return queryset
        user = self.request.user
        if not user or not user.is_authenticated:
            return queryset.none()
        return queryset.filter(created_by=user)

    def filter_involved(self, queryset, name, value):
        """The reader's own proposals, as anyone but staff and support reads
        them: a staff member's "My proposals" lists what they take part in,
        not the whole site (``permissions.involved_proposals``)."""
        if not value:
            return queryset
        user = self.request.user
        if not user or not user.is_authenticated:
            return queryset.none()
        return queryset.filter(
            id__in=proposal_permissions.involved_proposals(user).values("id")
        )

    def filter_panel_uuid(self, queryset, name, value):
        """Proposals routed to the panel, among those whose panel the reader
        is shown: a filter must not tell what the proposal payload hides (the
        applicant team its own proposal's panel, an evaluator outside the call
        team a panel it may not view)."""
        return proposals_with_known_panel(
            queryset.filter(panel__uuid=value), self.request.user
        )

    def filter_evaluation_track(self, queryset, name, value):
        """Proposals on the track, among those whose track the reader is
        shown (``proposals_with_known_track``)."""
        return proposals_with_known_track(
            queryset.filter(evaluation_track=value), self.request.user
        )

    def filter_science_domain_uuid(self, queryset, name, value):
        """Any of the proposal's fields counts, not only the primary one."""
        return queryset.filter(
            science_fields__sub_domain__domain__uuid=value
        ).distinct()

    def filter_science_sub_domain_uuid(self, queryset, name, value):
        return queryset.filter(science_fields__sub_domain__uuid=value).distinct()

    def filter_as_role(self, queryset, name, value):
        """Narrow the readable queryset to what one of the reader's roles reaches.

        In a peer-review deployment one person is routinely an applicant on one
        call, a reviewer on another, a call manager on a third and an offering
        manager for a provider. ``filter_proposals`` grants the *union* of all
        of that, so an unfiltered list mixes their own applications with every
        proposal of the calls they run. This intersects that union with a single
        role's own scope, so the reader can ask for one hat at a time.

        It only ever narrows. Every branch is a subset of what
        ``filter_proposals`` already granted, and an unrecognised role is
        rejected by the ChoiceFilter before it gets here — so this grants
        nothing that the plain list would have withheld, and callers still get
        today's permission checks on the objects themselves.
        """
        if not value:
            return queryset
        user = self.request.user
        if not user or not user.is_authenticated:
            return queryset.none()

        team = proposal_roles.applicant_team_proposal_ids(user)
        if value == ResponsibleRoles.APPLICANT:
            # The proposals whose team the user is on: a member added to
            # someone else's proposal (PROPOSAL.MEMBER / PROPOSAL.MANAGER) is
            # an applicant on it too, which ``my_proposals`` -- created_by
            # only -- misses, and an author removed from the team is not.
            return queryset.filter(id__in=team)

        if value == ResponsibleRoles.CALL_MANAGER:
            # Both ways a call is managed, as CALL_PERMISSION_SOURCES has it: a
            # CALL.MANAGER on the call itself, or a CUSTOMER.CALL_ORGANIZER on
            # the organisation running it. No distinct() needed for the reverse
            # join: filter_queryset_for_user already ends with one.
            return queryset.filter(
                Q(round__call__in=get_connected_calls(user, RoleEnum.CALL_MANAGER))
                | Q(
                    round__call__manager__customer__callmanagingorganisation__in=get_connected_call_organizers(
                        user
                    )
                )
            )

        if value == ResponsibleRoles.OFFERING_MANAGER:
            # Offering managers hold no call-scoped role at all, so the call
            # traversals above cannot see them; this is the same predicate that
            # granted them read access in the first place.
            # Nobody evaluates a proposal whose team they are on.
            return queryset.filter(id__in=get_offering_manager_proposals(user)).exclude(
                id__in=team
            )

        if value == ResponsibleRoles.PROPOSAL_ROLE:
            # An evaluator role (a rapporteur, say) is held per proposal, not
            # through a call role; the predicate that granted the access.
            return queryset.filter(id__in=proposal_roles.proposals_held_by(user))

        if value == ResponsibleRoles.PANEL_CHAIR:
            # The submitted proposals of the calls whose panel the user
            # chairs or vice-chairs; a panel member's reach, so a subset.
            return (
                queryset.filter(
                    Q(round__call__panel_chair=user)
                    | Q(round__call__panel_vice_chair=user)
                    | Q(round__panel_chair=user)
                    | Q(round__panel_vice_chair=user)
                )
                .filter(call_team.proposals_q(user, RoleEnum.CALL_PANEL_MEMBER))
                .exclude(state=models.Proposal.States.DRAFT)
                .exclude(id__in=team)
            )

        # Fails closed on a role with no call-role mapping: a new call-level role
        # added to ResponsibleRoles (the observer of waldur-mastermind#546 would
        # be one) becomes a valid choice the moment it is declared, and showing
        # it the whole readable union is the one outcome this filter prevents.
        call_role = {
            ResponsibleRoles.REVIEWER: RoleEnum.CALL_REVIEWER,
            ResponsibleRoles.PANEL_MEMBER: RoleEnum.CALL_PANEL_MEMBER,
        }.get(value)
        if not call_role:
            return queryset.none()

        # A reviewer: the proposals they hold reviewer work on -- a live
        # review, a sent assignment they have not declined, a contribution
        # that still counts -- as models.filter_proposals grants them. The
        # call's reviewer role is the pool and grants no proposal by itself.
        # A panel member: the submitted proposals of the rounds they sit
        # for, as the committee.
        if value == ResponsibleRoles.REVIEWER:
            by_role = (
                Q(pk__in=get_reviewed_proposals(user))
                | Q(pk__in=get_assigned_proposals(user))
                | Q(pk__in=get_contributed_proposals(user))
            )
        else:
            by_role = call_team.panel_proposals_q(user) & ~Q(
                state=models.Proposal.States.DRAFT
            )
        return queryset.filter(by_role).exclude(id__in=team)

    class Meta:
        model = models.Proposal
        fields = []


class ProposalRoleAssignmentFilter(django_filters.FilterSet):
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-protected-call-detail",
        field_name="proposal__round__call__uuid",
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    is_active = django_filters.BooleanFilter(
        field_name="revoked_at", lookup_expr="isnull", widget=BooleanWidget
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="proposal__round__uuid"
    )
    approval_state = django_filters.ChoiceFilter(
        choices=PickApprovalStates.choices,
        label="Where a pick waiting for a call manager's approval stands",
    )

    class Meta:
        model = models.ProposalRoleAssignment
        fields = []


# A shorter query would put nearly every review through the check of who may
# know its reviewer.
REVIEWER_NAME_MIN_LENGTH = 3


class ReviewFilter(django_filters.FilterSet):
    if TYPE_CHECKING:
        request: "UserRequest"  # The views that use the filter require sign-in.

    proposal = core_filters.URLFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    proposal_name = django_filters.CharFilter(
        field_name="proposal__name", lookup_expr="icontains"
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label=(
            "Part of the proposal's name or ID, or, from three characters, of "
            "the reviewer's name where the user may know who wrote the review"
        ),
    )
    organization_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="proposal__round__call__manager__customer__uuid",
    )
    o = django_filters.OrderingFilter(fields=("created", "state"))
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail",
        field_name="proposal__round__call__uuid",
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="proposal__round__uuid"
    )
    # Who wrote a blind review is not told by matching on its author either.
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail",
        field_name="reviewer__uuid",
        method="filter_reviewer_uuid",
    )
    state = django_filters.MultipleChoiceFilter(
        choices=models.Review.States.choices, distinct=False
    )
    due_within_days = core_filters.DaysAheadFilter(
        method="filter_due_within_days",
        label="Due within days",
        help_text=(
            "Only reviews in progress whose deadline is at most this many days "
            "away, including ones already past it. Implies state=in_review."
        ),
    )
    managed_calls_only = django_filters.BooleanFilter(
        method="filter_managed_calls_only",
        widget=BooleanWidget,
        help_text=(
            "Only reviews on calls where the current user is call manager, "
            "the same scope as the call manager dashboard."
        ),
    )

    class Meta:
        model = models.Review
        fields = []

    def filter_due_within_days(self, queryset, name, value):
        # Also narrows to in-review reviews, whatever the state filter says.
        # NumberFilter yields a Decimal, which timedelta does not accept.
        return queryset.due_within(int(value))

    def filter_query(self, queryset, name, value):
        value = value.strip()
        if not value or searches_its_own(self.request):
            return queryset
        by_proposal = Q(proposal__name__icontains=value) | Q(
            proposal__slug__icontains=value
        )
        if len(value) < REVIEWER_NAME_MIN_LENGTH:
            return queryset.filter(by_proposal)
        # Matching on the reviewer's name tells who wrote a review, so it
        # counts only where the user may know that, as for reviewer_uuid. That
        # check runs per call, and per review for a blind one outside the call
        # team, so it is given only the reviews no other match already lists,
        # and only for a query long enough to name someone.
        by_reviewer = queryset.exclude(by_proposal).filter(
            Q(reviewer__first_name__icontains=value)
            | Q(reviewer__last_name__icontains=value)
            | Q(reviewer__query_field__icontains=core_utils.normalize_unicode(value))
        )
        known = reviews_with_known_reviewer(by_reviewer, self.request.user)
        return queryset.filter(by_proposal | Q(pk__in=known.values("pk")))

    def filter_reviewer_uuid(self, queryset, name, value):
        return reviews_with_known_reviewer(
            queryset.filter(reviewer__uuid=value), self.request.user
        )

    def filter_managed_calls_only(self, queryset, name, value):
        if not value:
            return queryset
        managed_call_ids = get_connected_calls(self.request.user, CallRole.MANAGER)
        return queryset.filter(proposal__round__call_id__in=managed_call_ids)


class RequestedOfferingFilter(django_filters.FilterSet):
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="offering__uuid",
        label="Offering",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail", field_name="offering__uuid"
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="offering__customer__uuid",
        label="Provider",
    )
    organization_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail", field_name="call__manager__customer__uuid"
    )
    call = core_filters.URLFilter(
        view_name="proposal-public-call-detail",
        field_name="call__uuid",
        label="Call",
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    call_state = django_filters.MultipleChoiceFilter(
        field_name="call__state",
        choices=CallStates.choices,
        label="Call state",
        distinct=False,
    )
    o = django_filters.OrderingFilter(
        fields=("created", "state", "offering__name", "call__name")
    )
    state = django_filters.MultipleChoiceFilter(
        choices=RequestedOfferingStates.choices, distinct=False
    )

    class Meta:
        model = models.RequestedOffering
        fields = []


class RequestedResourceFilter(django_filters.FilterSet):
    if TYPE_CHECKING:
        request: "UserRequest"  # The views that use the filter require sign-in.

    involved = django_filters.BooleanFilter(
        method="filter_involved",
        widget=BooleanWidget,
        label="Only requests of proposals the current user takes part in, "
        "leaving out those read only through staff or support access",
    )
    # RequestedResource reaches the offering through RequestedOffering; it has no
    # offering FK of its own, so the shorter path raises FieldError at query time.
    offering = core_filters.URLFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="requested_offering__offering__uuid",
        label="Offering",
    )
    offering_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-provider-offering-detail",
        field_name="requested_offering__offering__uuid",
    )
    resource = core_filters.URLFilter(
        view_name="marketplace-resource-detail",
        field_name="resource__uuid",
        label="Resource",
    )
    resource_uuid = core_filters.RelatedUUIDFilter(
        view_name="marketplace-resource-detail", field_name="resource__uuid"
    )
    proposal = core_filters.URLFilter(
        view_name="proposal-proposal-detail",
        field_name="proposal__uuid",
        label="Proposal",
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    provider_uuid = core_filters.RelatedUUIDFilter(
        view_name="customer-detail",
        field_name="requested_offering__offering__customer__uuid",
        label="Provider",
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail",
        field_name="requested_offering__call__uuid",
    )
    proposal_state = django_filters.MultipleChoiceFilter(
        field_name="proposal__state",
        choices=ProposalStates.choices,
        label="Proposal state",
        distinct=False,
    )
    query = django_filters.CharFilter(
        method="filter_query",
        label="Search by offering, proposal, call or resource name",
    )
    o = django_filters.OrderingFilter(
        fields=(
            ("created", "created"),
            ("requested_offering__offering__name", "offering__name"),
            ("resource__name", "resource__name"),
            ("resource__state", "resource__state"),
            ("proposal__name", "proposal__name"),
            ("proposal__state", "proposal__state"),
            ("proposal__round__call__name", "call__name"),
        )
    )

    def filter_involved(self, queryset, name, value):
        """As ``ProposalFilter.filter_involved``, so "My proposals" and its
        resource lens list the same proposals."""
        if not value:
            return queryset
        user = self.request.user
        if not user or not user.is_authenticated:
            return queryset.none()
        return proposal_permissions.involved_requested_resources(user, queryset)

    def filter_query(self, queryset, name, value):
        # The four names a row actually shows, so the box matches what is read.
        return queryset.filter(
            Q(requested_offering__offering__name__icontains=value)
            | Q(proposal__name__icontains=value)
            | Q(proposal__round__call__name__icontains=value)
            | Q(resource__name__icontains=value)
        )

    class Meta:
        model = models.RequestedResource
        fields = ["created"]


class CallWorkflowStepNotificationRuleFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail",
        field_name="workflow_step__call__uuid",
    )
    workflow_step_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-call-workflow_step-detail",
        field_name="workflow_step__uuid",
    )
    step = django_filters.CharFilter(field_name="workflow_step__key")
    trigger = django_filters.CharFilter()
    is_enabled = django_filters.BooleanFilter()

    class Meta:
        model = models.CallWorkflowStepNotificationRule
        fields = []


class ExpertContractFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-protected-call-detail", field_name="call__uuid"
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="round__uuid"
    )
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    for_whole_call = django_filters.BooleanFilter(
        field_name="round", lookup_expr="isnull", widget=BooleanWidget
    )
    is_signed = django_filters.BooleanFilter(
        method="filter_is_signed", widget=BooleanWidget
    )
    has_access = django_filters.BooleanFilter(widget=BooleanWidget)
    query = django_filters.CharFilter(method="filter_query")

    class Meta:
        model = models.ExpertContract
        fields = []

    def filter_is_signed(self, queryset, name, value):
        return queryset.filter(signed_on__isnull=not value)

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__email__icontains=value)
            | Q(reference__icontains=value)
        )


class ProposalProjectRoleMappingFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )

    class Meta:
        model = models.ProposalProjectRoleMapping
        fields = []


# =============================================================================
# Reviewer Profile Filters
# =============================================================================


class ExpertiseCategoryFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    code = django_filters.CharFilter(lookup_expr="icontains")
    parent_uuid = core_filters.RelatedUUIDFilter(
        view_name="expertise-category-detail", field_name="parent__uuid"
    )
    level = django_filters.NumberFilter()
    o = django_filters.OrderingFilter(fields=("code", "name", "level"))

    class Meta:
        model = models.ExpertiseCategory
        fields = []


class ReviewerRegistryFilter(django_filters.FilterSet):
    query = django_filters.CharFilter(method="filter_query")
    standing = django_filters.MultipleChoiceFilter(
        choices=ReviewerStandings.choices, distinct=False
    )
    publication_pending = django_filters.BooleanFilter(
        method="filter_publication_pending", widget=BooleanWidget
    )
    o = django_filters.OrderingFilter(
        fields=(
            ("user__first_name", "user_name"),
            ("user__email", "user_email"),
            ("standing_changed_at", "standing_changed_at"),
            "created",
        )
    )

    class Meta:
        model = models.ReviewerProfile
        fields = []

    def filter_query(self, queryset, name, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__email__icontains=value)
            | Q(user__username__icontains=value)
        )

    def filter_publication_pending(self, queryset, name, value):
        pending = Q(publication_requests__state=CoreReviewStates.PENDING)
        return (
            queryset.filter(pending).distinct() if value else queryset.exclude(pending)
        )


class ReviewerProfileFilter(django_filters.FilterSet):
    user_uuid = core_filters.RelatedUUIDFilter(
        view_name="user-detail", field_name="user__uuid"
    )
    orcid_id = django_filters.CharFilter(lookup_expr="iexact")
    user_email = django_filters.CharFilter(
        field_name="user__email", lookup_expr="icontains"
    )
    user_name = django_filters.CharFilter(method="filter_user_name")
    has_orcid = django_filters.BooleanFilter(
        method="filter_has_orcid", widget=BooleanWidget
    )
    # Through a reviewer's expertise, of which they have many: without
    # DISTINCT a reviewer with two matching keywords was listed twice.
    expertise_keyword = django_filters.CharFilter(
        field_name="expertise_set__expertise_keyword",
        lookup_expr="icontains",
        distinct=True,
    )
    expertise_category_uuid = core_filters.RelatedUUIDFilter(
        view_name="expertise-category-detail",
        field_name="expertise_set__expertise_category__uuid",
        distinct=True,
    )
    o = core_filters.ExtendedOrderingFilter(
        fields=(
            # full_name is a property: order by the fields it joins.
            (("user__first_name", "user__last_name"), "user_name"),
            ("user__email", "user_email"),
            ("created", "created"),
        )
    )

    class Meta:
        model = models.ReviewerProfile
        fields = []

    def filter_user_name(self, queryset, name, value):
        return queryset.filter(
            Q(user__first_name__icontains=value)
            | Q(user__last_name__icontains=value)
            | Q(user__query_field__icontains=core_utils.normalize_unicode(value))
            | Q(alternative_names__icontains=value)
        )

    def filter_has_orcid(self, queryset, name, value):
        if value:
            return queryset.exclude(orcid_id="").exclude(orcid_id__isnull=True)
        return queryset.filter(Q(orcid_id="") | Q(orcid_id__isnull=True))


# =============================================================================
# COI Filters
# =============================================================================


class ConflictOfInterestFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="proposal__round__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail", field_name="reviewer__uuid"
    )
    reviewer_name = django_filters.CharFilter(method="filter_reviewer_name")
    coi_type = django_filters.MultipleChoiceFilter(
        choices=_choices(models.ConflictOfInterest, "coi_type"),
        distinct=False,
    )
    severity = django_filters.ChoiceFilter(
        choices=_choices(models.ConflictOfInterest, "severity")
    )
    status = django_filters.MultipleChoiceFilter(
        choices=_choices(models.ConflictOfInterest, "status"),
        distinct=False,
    )
    detection_method = django_filters.MultipleChoiceFilter(
        choices=_choices(models.ConflictOfInterest, "detection_method"),
        distinct=False,
    )
    o = django_filters.OrderingFilter(
        fields=("detected_at", "severity", "status", "created")
    )

    class Meta:
        model = models.ConflictOfInterest
        fields = []

    def filter_reviewer_name(self, queryset, name, value):
        return core_filters.filter_by_full_name(queryset, value, "user")


class COIDisclosureFormFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail", field_name="reviewer__uuid"
    )
    is_current = django_filters.BooleanFilter(widget=BooleanWidget)
    certified = django_filters.BooleanFilter(widget=BooleanWidget)
    o = django_filters.OrderingFilter(
        fields=("created", "certification_date", "valid_until")
    )

    class Meta:
        model = models.COIDisclosureForm
        fields = []


class CallReviewerPoolFilter(django_filters.FilterSet):
    if TYPE_CHECKING:
        request: "UserRequest"  # The views that use the filter require sign-in.

    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail", field_name="reviewer__uuid"
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail",
        method="filter_round_uuid",
        label="The pool of this round: its own entries and those of every round.",
    )
    invitation_status = django_filters.MultipleChoiceFilter(
        choices=_choices(models.CallReviewerPool, "invitation_status"),
        method="filter_invitation_status",
    )
    my_invitations = django_filters.BooleanFilter(
        method="filter_my_invitations",
        widget=BooleanWidget,
    )
    o = django_filters.OrderingFilter(
        fields=(
            "invited_at",
            "expertise_match_score",
            ("open_assignments", "current_assignments"),
            "created",
        )
    )

    def filter_round_uuid(self, queryset, name, value):
        return queryset.filter(Q(round__isnull=True) | Q(round__uuid=value))

    def filter_invitation_status(self, queryset, name, value):
        """Match the effective status: a pending invitation past its deadline is expired."""
        if not value:
            return queryset
        return queryset.filter(reviewer_pool_invitation_status_q(value))

    def filter_my_invitations(self, queryset, name, value):
        """Filter to show only invitations for the current user."""
        if not value:
            return queryset
        user = self.request.user
        if not user or not user.is_authenticated:
            return queryset.none()
        return queryset.filter(models.CallReviewerPool.addressed_to(user))

    class Meta:
        model = models.CallReviewerPool
        fields = []


class COIDetectionJobFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    job_type = django_filters.ChoiceFilter(
        choices=_choices(models.COIDetectionJob, "job_type")
    )
    state = django_filters.MultipleChoiceFilter(
        choices=_choices(models.COIDetectionJob, "state"), distinct=False
    )
    o = django_filters.OrderingFilter(
        fields=("created", "started_at", "completed_at", "state")
    )

    class Meta:
        model = models.COIDetectionJob
        fields = []


class BulkStepDecisionFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    state = django_filters.MultipleChoiceFilter(
        choices=_choices(models.BulkStepDecision, "state"), distinct=False
    )
    dry_run = django_filters.BooleanFilter()
    # A dialog follows one run in the background by its summary.
    uuid = django_filters.UUIDFilter()
    o = django_filters.OrderingFilter(fields=("created", "completed_at", "state"))

    class Meta:
        model = models.BulkStepDecision
        fields = []


class ReviewerBidFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail", field_name="reviewer__uuid"
    )
    bid = django_filters.MultipleChoiceFilter(
        choices=_choices(models.ReviewerBid, "bid"), distinct=False
    )
    o = django_filters.OrderingFilter(fields=("submitted_at", "modified_at", "bid"))

    class Meta:
        model = models.ReviewerBid
        fields = []


class ReviewerSuggestionFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail", field_name="reviewer__uuid"
    )
    status = django_filters.MultipleChoiceFilter(
        choices=_choices(models.ReviewerSuggestion, "status"),
        distinct=False,
    )
    min_affinity_score = django_filters.NumberFilter(
        field_name="affinity_score", lookup_expr="gte"
    )
    o = django_filters.OrderingFilter(
        fields=("affinity_score", "created", "status", "reviewed_at")
    )

    class Meta:
        model = models.ReviewerSuggestion
        fields = []


# =============================================================================
# Assignment Batch Filters
# =============================================================================


class AssignmentBatchFilter(django_filters.FilterSet):
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="call__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail",
        field_name="reviewer_pool_entry__reviewer__uuid",
    )
    reviewer_pool_entry_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-reviewer-pool-detail", field_name="reviewer_pool_entry__uuid"
    )
    status = django_filters.MultipleChoiceFilter(
        choices=_choices(models.AssignmentBatch, "status"),
        method="filter_status",
    )
    source = django_filters.MultipleChoiceFilter(
        choices=_choices(models.AssignmentBatch, "source"), distinct=False
    )
    sent_after = django_filters.DateTimeFilter(field_name="sent_at", lookup_expr="gte")
    sent_before = django_filters.DateTimeFilter(field_name="sent_at", lookup_expr="lte")
    o = django_filters.OrderingFilter(
        fields=("created", "sent_at", "expires_at", "status")
    )

    def filter_status(self, queryset, name, value):
        """Match the effective status: a sent batch past its deadline is expired."""
        if not value:
            return queryset
        return queryset.filter(assignment_batch_status_q(value))

    class Meta:
        model = models.AssignmentBatch
        fields = []


class AssignmentItemFilter(django_filters.FilterSet):
    batch_uuid = core_filters.RelatedUUIDFilter(
        view_name="assignment-batch-detail", field_name="batch__uuid"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="batch__call__uuid"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    reviewer_uuid = core_filters.RelatedUUIDFilter(
        view_name="reviewer-profile-detail",
        field_name="batch__reviewer_pool_entry__reviewer__uuid",
    )
    status = django_filters.MultipleChoiceFilter(
        choices=_choices(models.AssignmentItem, "status"),
        method="filter_status",
    )
    has_coi = django_filters.BooleanFilter()
    min_affinity_score = django_filters.NumberFilter(
        field_name="affinity_score", lookup_expr="gte"
    )
    o = django_filters.OrderingFilter(
        fields=("created", "affinity_score", "status", "responded_at")
    )

    def filter_status(self, queryset, name, value):
        """Match the effective status: a pending item past its deadline is expired."""
        if not value:
            return queryset
        return queryset.filter(assignment_item_status_q(value))

    class Meta:
        model = models.AssignmentItem
        fields = []


class ProposalRankingFilter(django_filters.FilterSet):
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="round__uuid"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="round__call__uuid"
    )
    panel_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-protected-call-panels",
        field_name="proposal__panel__uuid",
    )
    meeting_note_uuid = core_filters.RelatedUUIDFilter(
        view_name="round-meeting-note-detail",
        field_name="meeting_note__uuid",
        help_text=(
            "A round report's ranking; without it the list is the round's "
            "overall ranking."
        ),
    )
    o = django_filters.OrderingFilter(
        fields=(
            "rank",
            "final_score",
            ("proposal__name", "proposal_name"),
            "modified",
        )
    )

    class Meta:
        model = models.ProposalRanking
        fields = []


class RoundMeetingNoteFilter(django_filters.FilterSet):
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", field_name="round__uuid"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", field_name="round__call__uuid"
    )
    call_step_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-call-workflow_step-detail",
        field_name="call_step__uuid",
    )
    is_report = django_filters.BooleanFilter(
        field_name="call_step", lookup_expr="isnull", exclude=True
    )

    class Meta:
        model = models.RoundMeetingNote
        fields = []


class WorkflowMailDeliveryFilter(django_filters.FilterSet):
    """The filters of a round's sent workflow mail (``sent_mails``)."""

    trigger = core_filters.LooseMultipleChoiceFilter(
        distinct=False,
        help_text="What the mail was sent on: a step trigger (step_started, "
        "deadline_approaching, ...) or the proposal state it announced "
        "(submitted, accepted, rejected, ...). Several values match any of them.",
    )
    template = core_filters.LooseMultipleChoiceFilter(
        distinct=False,
        help_text="The mail's template, such as proposal_state_changed for the "
        "results mail. Several values match any of them.",
    )
    status = django_filters.MultipleChoiceFilter(
        field_name="delivery__status",
        choices=logging_models.NotificationDelivery.Status.choices,
        distinct=False,
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail", field_name="proposal__uuid"
    )
    # On the read time ``sent_mails.round_mails`` annotates.
    seen = django_filters.BooleanFilter(
        field_name="seen_at",
        lookup_expr="isnull",
        exclude=True,
        distinct=False,
        help_text="Only copies read in the portal (true), or not (false).",
    )

    class Meta:
        model = models.WorkflowMailDelivery
        fields = []


class StepDiscussionFilter(django_filters.FilterSet):
    state = django_filters.ChoiceFilter(
        choices=(("open", "Open"), ("closed", "Closed")), method="filter_state"
    )
    call_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-public-call-detail", method="filter_call"
    )
    round_uuid = core_filters.RelatedUUIDFilter(
        view_name="call-round-detail", method="filter_round"
    )
    proposal_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-proposal-detail",
        field_name="proposal_step__proposal__uuid",
    )
    call_step_uuid = core_filters.RelatedUUIDFilter(
        view_name="proposal-call-workflow_step-detail", method="filter_call_step"
    )
    mine = django_filters.BooleanFilter(
        method="filter_mine",
        widget=BooleanWidget,
        label="Only the discussions the caller takes part in",
    )

    class Meta:
        model = models.StepDiscussion
        fields = []

    def filter_state(self, queryset, name, value):
        return queryset.filter(closed_at__isnull=value == "open")

    def filter_call(self, queryset, name, value):
        return queryset.filter(
            Q(proposal_step__proposal__round__call__uuid=value)
            | Q(round_step__round__call__uuid=value)
        )

    def filter_round(self, queryset, name, value):
        return queryset.filter(
            Q(proposal_step__proposal__round__uuid=value)
            | Q(round_step__round__uuid=value)
        )

    def filter_call_step(self, queryset, name, value):
        return queryset.filter(
            Q(proposal_step__call_step__uuid=value)
            | Q(round_step__call_step__uuid=value)
        )

    def filter_mine(self, queryset, name, value):
        user = getattr(self.request, "user", None)
        if value is None or user is None or not user.is_authenticated:
            return queryset
        mine = Q(id__in=step_discussions.participating_ids(user))
        return queryset.filter(mine) if value else queryset.exclude(mine)


class CallTemplateFilter(django_filters.FilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    is_published = django_filters.BooleanFilter(widget=BooleanWidget)
    o = django_filters.OrderingFilter(fields=("name", "created", "modified"))

    class Meta:
        model = models.CallTemplate
        fields = ["name", "is_published"]


# Facets of the proposal lists; see waldur_core.core.facets.
PROPOSAL_FACETS = (
    Facet("state", field="state", params=("state",), labels=ProposalStates.choices),
    Facet(
        "call",
        field="round__call__uuid",
        label="round__call__name",
        params=("call_uuid",),
    ),
    Facet(
        "organization",
        field="round__call__manager__customer__uuid",
        label="round__call__manager__customer__name",
        params=("organization_uuid",),
    ),
    Facet("workflow_step", field="current_step__step", params=("workflow_step",)),
    Facet(
        "round",
        field="round__uuid",
        params=("round", "round_uuid"),
        describe=round_names,
    ),
    Facet(
        "applicant",
        field="created_by__uuid",
        params=("created_by_uuid",),
        describe=applicant_names,
        visible=lambda view, rows: attributed_proposals(
            rows, view.request.user, attributes=("username", "full_name")
        ),
    ),
    Facet(
        "panel",
        field="panel__uuid",
        label="panel__name",
        params=("panel_uuid",),
        visible=lambda view, rows: proposals_with_known_panel(rows, view.request.user),
    ),
    # A proposal counts under every domain one of its fields is in.
    Facet(
        "science_domain",
        field="science_fields__sub_domain__domain__uuid",
        label="science_fields__sub_domain__domain__name",
        params=("science_domain_uuid",),
    ),
)

REVIEW_FACETS = (
    Facet(
        "state",
        field="state",
        params=("state",),
        labels=models.Review.States.choices,
    ),
    Facet(
        "call",
        field="proposal__round__call__uuid",
        label="proposal__round__call__name",
        params=("call_uuid",),
    ),
    Facet(
        "organization",
        field="proposal__round__call__manager__customer__uuid",
        label="proposal__round__call__manager__customer__name",
        params=("organization_uuid",),
    ),
    Facet(
        "proposal",
        field="proposal__uuid",
        label="proposal__name",
        params=("proposal", "proposal_uuid", "proposal_name"),
    ),
    Facet(
        "round",
        field="proposal__round__uuid",
        params=("round_uuid",),
        describe=round_names,
    ),
    Facet(
        "reviewer",
        field="reviewer__uuid",
        params=("reviewer_uuid",),
        describe=reviewer_names,
        visible=lambda view, rows: reviews_with_known_reviewer(rows, view.request.user),
    ),
)

REQUESTED_OFFERING_FACETS = (
    Facet(
        "state",
        field="state",
        params=("state",),
        labels=RequestedOfferingStates.choices,
    ),
    Facet(
        "offering",
        field="offering__uuid",
        label="offering__name",
        params=("offering", "offering_uuid"),
    ),
    Facet(
        "provider",
        field="offering__customer__uuid",
        label="offering__customer__name",
        params=("provider_uuid",),
    ),
    Facet(
        "organization",
        field="call__manager__customer__uuid",
        label="call__manager__customer__name",
        params=("organization_uuid",),
    ),
    Facet("call", field="call__uuid", label="call__name", params=("call", "call_uuid")),
    Facet(
        "call_state",
        field="call__state",
        params=("call_state",),
        labels=CallStates.choices,
    ),
)


def _filter_customers_is_call_managing_organization(queryset, name, value):
    is_cmo = Exists(
        models.CallManagingOrganisation.objects.filter(customer_id=OuterRef("pk"))
    )
    return queryset.filter(is_cmo) if value else queryset.exclude(is_cmo)


CUSTOMER_CALL_MANAGING_ORGANISATION = filter_contributions.FilterContribution(
    key="proposal.customer_call_managing_organisation",
    filters={
        "is_call_managing_organization": django_filters.BooleanFilter(
            widget=BooleanWidget,
            method=_filter_customers_is_call_managing_organization,
            label="Filter by customers that are call managing organizations.",
        ),
    },
)


def _filter_offerings_accessible_via_calls(queryset, name, value):
    # Deliberately loose and frozen: this filter is published API surface, so
    # it keeps the meaning it shipped with. open_for_proposals is the one that
    # answers "can a proposal be submitted for this offering right now".
    if value is None:
        return queryset
    offering_ids = models.RequestedOffering.objects.offering_ids_in_active_calls()
    return (
        queryset.filter(id__in=offering_ids)
        if value
        else queryset.exclude(id__in=offering_ids)
    )


def _filter_offerings_open_for_proposals(queryset, name, value):
    if value is None:
        return queryset
    offering_ids = models.RequestedOffering.objects.offering_ids_open_for_proposals()
    return (
        queryset.filter(id__in=offering_ids)
        if value
        else queryset.exclude(id__in=offering_ids)
    )


OFFERING_PROPOSAL_FILTERS = filter_contributions.FilterContribution(
    key="proposal.offering_calls",
    filters={
        "accessible_via_calls": django_filters.BooleanFilter(
            label="Accessible via calls",
            method=_filter_offerings_accessible_via_calls,
            help_text=(
                "Deprecated: offerings accepted on an active call, regardless of "
                "whether a proposal can actually be submitted for them. Use "
                "open_for_proposals instead."
            ),
        ),
        "open_for_proposals": django_filters.BooleanFilter(
            label="Open for proposals",
            method=_filter_offerings_open_for_proposals,
            help_text=(
                "Offerings that can be requested through a call right now: accepted "
                "on an active call with a round that is open, and covered by a "
                "resource template when the call defines any."
            ),
        ),
    },
)


def _filter_orders_from_award(queryset, name, value):
    """Orders an allocation placed to provision an awarded proposal (or
    every other order): the create order of a resource an award item
    points at, as the proposal app tells the award's order apart
    (``awarded_order_refused``). Later orders on that resource -- a
    limit change, the termination -- are ordinary orders."""
    from_award = Q(type=OrderTypes.CREATE) & Q(
        Exists(
            models.AwardedResource.objects.filter(resource_id=OuterRef("resource_id"))
        )
    )
    return queryset.filter(from_award if value else ~from_award)


ORDER_AWARD_FILTER = filter_contributions.FilterContribution(
    key="proposal.order_award",
    filters={
        "from_award": django_filters.BooleanFilter(
            method=_filter_orders_from_award,
            label="Placed by a proposal's award",
        ),
    },
)


def _provided_to(user):
    """The resources whose award ``user`` is shown (``order_link``'s
    ``load_resource_awards``): those they see on the provider's side. The
    award filters match no other, so a resource's own users cannot learn by
    filtering what the row withholds."""
    resources = resources_models.Resource.objects.all()
    if user is None or not user.is_authenticated:
        return resources.none()
    return resources.filter_for_service_provider(user)


def _filter_resources_from_award(queryset, name, value, ctx):
    """Resources delivered for an awarded proposal (or every other resource):
    those an award item points at, once the provider has approved their
    create order. An order still to be approved is on the provider's order
    list, and a refused one provisioned nothing. An award brought in without
    an order, by an import, counts as approved."""
    not_approved = Exists(
        orders_models.Order.objects.filter(
            resource_id=OuterRef("pk"),
            type=OrderTypes.CREATE,
            state__in=(
                OrderStates.PENDING_CONSUMER,
                OrderStates.PENDING_PROVIDER,
                OrderStates.REJECTED,
                OrderStates.CANCELED,
            ),
        )
    )
    delivered = (
        Q(Exists(models.AwardedResource.objects.filter(resource_id=OuterRef("pk"))))
        & ~not_approved
        & Q(pk__in=_provided_to(ctx.user).values("pk"))
    )
    return queryset.filter(delivered if value else ~delivered)


def _filter_resources_by_award_call(queryset, name, value, ctx):
    return queryset.filter(
        Exists(
            models.AwardedResource.objects.filter(
                resource_id=OuterRef("pk"), proposal__round__call__uuid=value
            )
        ),
        pk__in=_provided_to(ctx.user).values("pk"),
    )


RESOURCE_AWARD_FILTERS = filter_contributions.FilterContribution(
    key="proposal.resource_award",
    filters={
        "from_award": django_filters.BooleanFilter(
            method=filter_contributions.with_context(_filter_resources_from_award),
            label="Delivered for a proposal's award",
            help_text=(
                "Resources an awarded proposal is given, once their order is "
                "approved: those waiting for approval and those refused are "
                "left out. Matches only what the caller sees as its provider."
            ),
        ),
        "award_call_uuid": core_filters.RelatedUUIDFilter(
            view_name="proposal-public-call-detail",
            method=filter_contributions.with_context(_filter_resources_by_award_call),
            label="UUID of the call that awarded the resource",
            help_text="Matches only what the caller sees as its provider.",
        ),
    },
)


def _filter_form_templates(queryset, name, value):
    if value is None:
        return queryset
    templates = proposal_permissions.form_templates(queryset)
    return (
        queryset.filter(pk__in=templates.values("pk"))
        if value
        else queryset.exclude(pk__in=templates.values("pk"))
    )


CHECKLIST_FORM_TEMPLATES = filter_contributions.FilterContribution(
    key="proposal.checklist_form_templates",
    filters={
        "is_form_template": django_filters.BooleanFilter(
            widget=BooleanWidget,
            method=_filter_form_templates,
            label=(
                "Application and step forms no call owns: the templates a "
                "call's forms start from."
            ),
        ),
    },
)
