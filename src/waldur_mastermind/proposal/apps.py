from django.apps import AppConfig
from django.db.models import signals


class ProposalConfig(AppConfig):
    name = "waldur_mastermind.proposal"
    verbose_name = "Proposal"

    def ready(self):
        from waldur_core.checklist.enums import AutofillSources
        from waldur_core.checklist.utils import (
            AUTOFILL_RESOLVERS,
            CHECKLIST_CREATE_GRANTS,
            CHECKLIST_DELETE_GRANTS,
            CHECKLIST_EDIT_GRANTS,
            CHECKLIST_READ_GRANTS,
            OUTSIDE_CONDITIONS,
            OUTSIDE_SOURCE_CHECKS,
        )
        from waldur_core.core import contributions, filter_contributions
        from waldur_core.logging import event_dispatch
        from waldur_core.logging import utils as logging_utils
        from waldur_core.logging.enums import EventType
        from waldur_core.permissions import signals as permission_signals
        from waldur_core.permissions.atomic_scopes import register_atomic_role_scope
        from waldur_core.permissions.utils import (
            register_expiration_guard,
            register_role_change_guard,
            register_role_event_describer,
        )
        from waldur_core.structure import serializers as structure_serializers
        from waldur_core.structure.managers import (
            register_read_only_project_provider,
            register_read_only_resource_provider,
        )
        from waldur_core.users.utils import register_invitation_scope_overseer
        from waldur_mastermind.marketplace import dependents as marketplace_dependents

        from . import (
            activity,
            administrative_checks,
            call_positions,
            call_team,
            earlier_answers,
            event_publishing,
            handlers,
            managers,
            models,
            offering_impact,
            offering_merge,
            order_link,
            permissions,
            project_link,
            reviewer_membership,
            single_manager,
            step_inputs,
            utils,
        )

        # The automatic administrative checks a call may run.
        administrative_checks.register_built_in_checks()

        # Whoever may update a call edits the forms it owns, and reads the
        # others it uses.
        CHECKLIST_EDIT_GRANTS.append(permissions.editable_call_forms)
        CHECKLIST_READ_GRANTS.append(permissions.readable_call_forms)
        # Whoever may create calls in an organisation maintains its form
        # templates. They, and whoever may update a call of it, read those
        # and the portal's.
        CHECKLIST_EDIT_GRANTS.append(permissions.editable_form_templates)
        CHECKLIST_DELETE_GRANTS.append(permissions.editable_form_templates)
        CHECKLIST_READ_GRANTS.append(permissions.readable_form_templates)
        CHECKLIST_CREATE_GRANTS.append(permissions.form_template_create_grant)
        # The forms of a call's steps may read what earlier steps answered.
        OUTSIDE_CONDITIONS["proposal.stepcontribution"] = (
            earlier_answers.outside_conditions
        )
        OUTSIDE_SOURCE_CHECKS.append(earlier_answers.check_source)
        # A form question may suggest the ORCID of the reviewer profile.
        AUTOFILL_RESOLVERS[AutofillSources.ORCID] = utils.reviewer_orcid

        # Calls are asked before the marketplace pulls an offering, a plan or
        # a component from under them, and follow a component's renaming.
        marketplace_dependents.register_provider(offering_impact.provider)
        marketplace_dependents.register_component_renamer(
            offering_impact.rename_component
        )
        # An offering merge names the calls' rows it changes, and is not
        # undone from under what they provisioned since.
        for model_label, describer in offering_merge.ROW_DESCRIBERS.items():
            marketplace_dependents.register_merge_row_describer(model_label, describer)
        marketplace_dependents.register_merge_undo_check(
            offering_merge.provisioned_since_merge
        )

        # Which award an order provisions.
        from waldur_mastermind.marketplace.orders import (
            serializers as orders_serializers,
        )

        contributions.register(
            orders_serializers.OrderDetailsSerializer, order_link.ORDER_AWARD
        )

        # Where a project awarded through a call came from.
        contributions.register(
            structure_serializers.ProjectSerializer,
            project_link.PROJECT_AWARDED_PROPOSAL,
        )

        # The expert positions a micro-app may be offered by (users/me).
        contributions.register(
            structure_serializers.UserMeSerializer,
            call_positions.USER_CALL_POSITIONS,
            subclasses=False,
        )

        # Before every other receiver of the call's revoked roles.
        permission_signals.role_revoked.connect(
            reviewer_membership.lock_entry_on_role_revoke,
            dispatch_uid="waldur_mastermind.proposal.lock_entry_on_role_revoke",
        )

        permission_signals.role_revoked.connect(
            handlers.clear_panel_chair_on_role_revoked,
            dispatch_uid="waldur_mastermind.proposal.clear_panel_chair_on_role_revoked",
        )

        permission_signals.role_revoked.connect(
            handlers.settle_slots_on_call_role_revoked,
            dispatch_uid="waldur_mastermind.proposal.settle_slots_on_call_role_revoked",
        )

        # After the panel chair handler, which takes them off the panels.
        permission_signals.role_revoked.connect(
            handlers.end_evaluator_roles_on_call_role_revoked,
            dispatch_uid=(
                "waldur_mastermind.proposal.end_evaluator_roles_on_call_role_revoked"
            ),
        )

        signals.m2m_changed.connect(
            handlers.end_evaluator_roles_on_leaving_panel,
            sender=models.CallPanel.members.through,
            dispatch_uid="waldur_mastermind.proposal.end_evaluator_roles_on_leaving_panel",
        )

        signals.pre_save.connect(
            handlers.remember_panel_chair,
            sender=models.CallPanel,
            dispatch_uid="waldur_mastermind.proposal.remember_panel_chair",
        )

        signals.post_save.connect(
            handlers.end_evaluator_roles_on_chair_change,
            sender=models.CallPanel,
            dispatch_uid="waldur_mastermind.proposal.end_evaluator_roles_on_chair_change",
        )

        # A panel's chair for one round, on a call whose team is per round.
        signals.pre_save.connect(
            handlers.remember_round_chair,
            sender=models.CallPanelRoundChair,
            dispatch_uid="waldur_mastermind.proposal.remember_round_chair",
        )

        signals.post_save.connect(
            handlers.end_evaluator_roles_on_round_chair_change,
            sender=models.CallPanelRoundChair,
            dispatch_uid=(
                "waldur_mastermind.proposal.end_evaluator_roles_on_round_chair_change"
            ),
        )

        signals.post_delete.connect(
            handlers.end_evaluator_roles_on_round_chair_removed,
            sender=models.CallPanelRoundChair,
            dispatch_uid=(
                "waldur_mastermind.proposal.end_evaluator_roles_on_round_chair_removed"
            ),
        )

        # One list of a call's reviewers: the pool and the reviewer role
        # are kept in step (see reviewer_membership).
        permission_signals.role_granted.connect(
            reviewer_membership.join_pool_on_role_grant,
            dispatch_uid="waldur_mastermind.proposal.join_pool_on_role_grant",
        )
        permission_signals.role_revoked.connect(
            reviewer_membership.leave_pool_on_role_revoke,
            dispatch_uid="waldur_mastermind.proposal.leave_pool_on_role_revoke",
        )
        signals.post_save.connect(
            reviewer_membership.close_assignments_on_leaving_pool,
            sender=models.CallReviewerPool,
            dispatch_uid="waldur_mastermind.proposal.close_assignments_on_leaving_pool",
        )
        signals.post_save.connect(
            reviewer_membership.grant_role_on_acceptance,
            sender=models.CallReviewerPool,
            dispatch_uid="waldur_mastermind.proposal.grant_role_on_acceptance",
        )

        # Before the next one, which locks the proposal: this locks its call
        # first, and what it refuses must leave nothing behind.
        register_atomic_role_scope(models.Proposal)
        permission_signals.role_granted.connect(
            single_manager.hand_over_on_manager_grant,
            dispatch_uid="waldur_mastermind.proposal.hand_over_on_manager_grant",
        )
        permission_signals.role_granted.connect(
            handlers.end_evaluation_on_joining_team,
            dispatch_uid="waldur_mastermind.proposal.end_evaluation_on_joining_team",
        )

        register_role_change_guard(handlers.guard_proposal_team_change)
        register_role_change_guard(handlers.guard_call_reviewer_grant)
        # A call's panel members and reviewers are named where its team is.
        register_role_change_guard(call_team.guard_team_scope)
        # A call manager reads the projects the call allocated, and in them
        # only the resources the allocation provisioned.
        register_read_only_project_provider(managers.get_call_managed_project_ids)
        register_read_only_resource_provider(managers.get_call_allocated_resource_ids)
        register_invitation_scope_overseer(
            handlers.oversees_proposal_invitations,
            permissions.proposals_overseen_by,
        )
        # A proposal never loses its last manager to expiry either.
        register_expiration_guard(handlers.is_last_proposal_manager_role)
        # Team changes are logged once, by the generic role event, which
        # this enriches with the proposal's state.
        register_role_event_describer(
            models.Proposal, handlers.describe_proposal_role_event
        )

        # Submitted-proposal team roles must not be auto-revoked on expiration.
        register_expiration_guard(handlers.is_submitted_proposal_role)

        # Register signal handlers
        signals.post_save.connect(
            handlers.create_checklist_completion,
            sender=models.Proposal,
            dispatch_uid="waldur_mastermind.proposal.create_checklist_completion",
        )
        signals.post_save.connect(
            handlers.close_open_reviews_on_decision,
            sender=models.Proposal,
            dispatch_uid="waldur_mastermind.proposal.close_open_reviews_on_decision",
        )
        signals.post_save.connect(
            handlers.create_request_checklist_completion,
            sender=models.RequestedResource,
            dispatch_uid="waldur_mastermind.proposal.create_request_checklist_completion",
        )
        signals.pre_delete.connect(
            handlers.delete_checklist_completion,
            sender=models.Proposal,
            dispatch_uid="waldur_mastermind.proposal.delete_checklist_completion",
        )
        for model in (models.Call, models.Round, models.Proposal):
            signals.pre_delete.connect(
                handlers.revoke_roles_on_scope_deletion,
                sender=model,
                dispatch_uid=(
                    "waldur_mastermind.proposal.revoke_roles_on_scope_deletion"
                    f"_{model.__name__}"
                ),
            )
        signals.post_save.connect(
            handlers.attach_review_contribution,
            sender=models.Review,
            dispatch_uid="waldur_mastermind.proposal.attach_review_contribution",
        )
        signals.post_save.connect(
            handlers.attach_assignment_contribution,
            sender=models.AssignmentItem,
            dispatch_uid="waldur_mastermind.proposal.attach_assignment_contribution",
        )
        signals.post_save.connect(
            handlers.settle_slots_on_conflict,
            sender=models.ConflictOfInterest,
            dispatch_uid="waldur_mastermind.proposal.settle_slots_on_conflict",
        )
        for signal in (signals.post_save, signals.post_delete):
            signal.connect(
                handlers.settle_expert_contract_change,
                sender=models.ExpertContract,
                dispatch_uid=(
                    "waldur_mastermind.proposal.settle_expert_contract_change"
                ),
            )
        signals.post_save.connect(
            handlers.settle_slots_on_contract_requirement,
            sender=models.Call,
            dispatch_uid=(
                "waldur_mastermind.proposal.settle_slots_on_contract_requirement"
            ),
        )
        signals.pre_delete.connect(
            handlers.delete_contribution_completions,
            sender=models.StepContribution,
            dispatch_uid="waldur_mastermind.proposal.delete_contribution_completions",
        )
        signals.pre_delete.connect(
            handlers.remember_call_forms,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.remember_call_forms",
        )
        signals.post_delete.connect(
            handlers.delete_call_forms,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.delete_call_forms",
        )
        for model in (models.CallOfferingComponent, models.CallResourcePool):
            for signal in (signals.post_save, signals.post_delete):
                signal.connect(
                    handlers.notify_provider_about_changed_terms,
                    sender=model,
                    dispatch_uid=(
                        "waldur_mastermind.proposal.notify_provider_about_changed_terms"
                        f"_{model.__name__}_{id(signal)}"
                    ),
                )
        signals.post_save.connect(
            handlers.notify_provider_about_offering_request,
            sender=models.RequestedOffering,
            dispatch_uid="waldur_mastermind.proposal.notify_provider_about_offering_request",
        )
        signals.post_save.connect(
            handlers.seed_workflow_steps,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.seed_workflow_steps",
        )
        signals.post_save.connect(
            handlers.seed_project_role_mappings,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.seed_project_role_mappings",
        )
        signals.post_save.connect(
            handlers.seed_proposal_field_config,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.seed_proposal_field_config",
        )

        # Who reads which part of a proposal's history: the call team all of
        # it, the applicant team what it is told, evaluators what they did.
        logging_utils.register_scope_event_filter(
            models.Proposal, activity.proposal_event_rows
        )
        # A review's history is the reviewer's and the call team's.
        logging_utils.register_scope_event_guard(
            models.Review, activity.can_view_review_event_feed
        )
        # A call's modifications are for its team (permissions.call_team_ids):
        # anyone else who sees the call (its reviewers and panel members)
        # reads only what is about them or done by them, not who else reviews
        # or sits on its panel. Its events still reach the managing
        # organisation's feed, which a call role does not open.
        logging_utils.register_scope_event_filter(
            models.Call, activity.call_event_rows, wider_feeds=True
        )
        # That a held decision was reopened tells that one had been made: only
        # those who may see held decisions learn it before the round publishes.
        logging_utils.register_event_type_guard(
            EventType.PROPOSAL_DECISION_REOPENED,
            permissions.proposals_with_held_decisions_hidden_from,
        )
        # As is that a decision is held at all.
        logging_utils.register_event_type_guard(
            EventType.PROPOSAL_DECISION_HELD,
            permissions.proposals_with_held_decisions_hidden_from,
        )
        # A round's history is the call team's: filed on the call, which
        # others may see too.
        for event_type in utils.ROUND_EVENT_TYPES:
            logging_utils.register_event_type_guard(
                event_type, permissions.calls_hiding_round_events_from
            )
        # So is who decided a step for many proposals at once, and why.
        logging_utils.register_event_type_guard(
            EventType.PROPOSAL_STEPS_DECIDED_IN_BULK,
            permissions.calls_hiding_round_events_from,
        )
        # Who released a report to the applicant is for those overseeing
        # the call: the applicant team reads the report, not who released it.
        logging_utils.register_event_type_guard(
            EventType.PROPOSAL_REPORT_RELEASED,
            step_inputs.proposals_hiding_report_releases_from,
        )

        # Step discussions: who belongs in their Matrix rooms, and when that
        # changes or the step ends.
        from waldur_mastermind.matrix_chat import scopes as room_scopes

        from . import step_discussions

        room_scopes.register(
            models.StepDiscussion,
            members=step_discussions.room_members,
            power_level=step_discussions.room_power_level,
            # What each member takes part as, shown beside their name.
            role_label=step_discussions.room_role_label,
            role_notice=step_discussions.ROLE_NOTICE,
            welcome=step_discussions.room_welcome,
            name=step_discussions.discussion_name,
            url=step_discussions.room_url,
            export_readers=step_discussions.export_reader_ids,
            ended=step_discussions.ended_ids,
            closing_reason=step_discussions.ROOM_CLOSING_REASON,
            # The record keeps the room's history: a discussion deleted with
            # its step, proposal or round has its room exported too.
            export_on_close=True,
            # Support joins only the rooms of discussions they are not kept
            # away from.
            may_join=step_discussions.may_join,
            # Nor do they see the others' rooms, members or exports, and one
            # who joined leaves once kept away.
            kept_from=step_discussions.kept_away_ids,
            scope_ids_for_user=step_discussions.discussion_ids_for_user,
            kind="step_discussion",
            subtitle=step_discussions.room_subtitle,
            select_related=(
                "proposal_step__call_step",
                "proposal_step__proposal__round__call",
                "round_step__call_step",
                "round_step__round__call",
                "panel",
            ),
        )
        signals.pre_save.connect(
            handlers.remember_discussion_settings,
            sender=models.CallWorkflowStep,
            dispatch_uid="waldur_mastermind.proposal.remember_discussion_settings",
        )
        signals.post_save.connect(
            handlers.follow_discussion_settings,
            sender=models.CallWorkflowStep,
            dispatch_uid="waldur_mastermind.proposal.follow_discussion_settings",
        )
        for signal in (signals.post_save, signals.post_delete):
            signal.connect(
                handlers.resync_discussions_on_requested_resource,
                sender=models.RequestedResource,
                dispatch_uid=(
                    "waldur_mastermind.proposal."
                    f"resync_discussions_on_requested_resource_{id(signal)}"
                ),
            )
        signals.post_save.connect(
            handlers.resync_discussions_on_requested_offering,
            sender=models.RequestedOffering,
            dispatch_uid="waldur_mastermind.proposal.resync_discussions_on_requested_offering",
        )
        signals.post_save.connect(
            handlers.follow_step_for_discussions,
            sender=models.ProposalWorkflowStepInstance,
            dispatch_uid="waldur_mastermind.proposal.follow_step_for_discussions",
        )
        signals.post_save.connect(
            handlers.follow_proposal_for_discussions,
            sender=models.Proposal,
            dispatch_uid="waldur_mastermind.proposal.follow_proposal_for_discussions",
        )
        for signal in (signals.post_save, signals.post_delete):
            signal.connect(
                handlers.resync_discussions_on_contribution,
                sender=models.StepContribution,
                dispatch_uid=(
                    "waldur_mastermind.proposal.resync_discussions_on_contribution"
                    f"_{id(signal)}"
                ),
            )
        signals.post_save.connect(
            handlers.resync_discussions_on_assignment,
            sender=models.ProposalRoleAssignment,
            dispatch_uid="waldur_mastermind.proposal.resync_discussions_on_assignment",
        )
        signals.post_save.connect(
            handlers.resync_discussions_on_conflict,
            sender=models.ConflictOfInterest,
            dispatch_uid="waldur_mastermind.proposal.resync_discussions_on_conflict",
        )
        for signal in (
            permission_signals.role_granted,
            permission_signals.role_revoked,
        ):
            signal.connect(
                handlers.resync_discussions_on_role_change,
                dispatch_uid=(
                    "waldur_mastermind.proposal.resync_discussions_on_role_change"
                    f"_{id(signal)}"
                ),
            )
        signals.m2m_changed.connect(
            handlers.resync_discussions_on_panel_members,
            sender=models.CallPanel.members.through,
            dispatch_uid="waldur_mastermind.proposal.resync_discussions_on_panel_members",
        )
        signals.post_save.connect(
            handlers.follow_panel_for_discussions,
            sender=models.CallPanel,
            dispatch_uid="waldur_mastermind.proposal.follow_panel_for_discussions",
        )
        signals.post_save.connect(
            handlers.follow_call_chairs_for_discussions,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.follow_call_chairs_for_discussions",
        )

        event_dispatch.register_event_chain(models.Call, event_publishing.call_chain)
        event_dispatch.register_event_chain(
            models.Proposal, event_publishing.proposal_chain
        )
        signals.post_save.connect(
            event_publishing.emit_call_state_changed,
            sender=models.Call,
            dispatch_uid="waldur_mastermind.proposal.emit_call_state_changed",
        )
        signals.post_save.connect(
            event_publishing.emit_proposal_state_changed,
            sender=models.Proposal,
            dispatch_uid="waldur_mastermind.proposal.emit_proposal_state_changed",
        )

        from waldur_core.permissions.pat_filtering import (
            combine_or,
            ids_q,
            register_pat_filter,
        )

        @register_pat_filter(models.CallManagingOrganisation)
        def _call_organizer(ids):
            return combine_or(
                ids_q("id", ids.get("call_organizer")),
                ids_q("customer_id", ids.get("customer")),
            )

        @register_pat_filter(models.Call)
        def _call(ids):
            # `get_scope_ancestors` does not walk a Call's manager, so we
            # don't either — bindings on customer/manager don't reach Call.
            return ids_q("id", ids.get("call"))

        @register_pat_filter(models.Proposal)
        def _proposal(ids):
            # Same — no ancestor inheritance for Proposal.
            return ids_q("id", ids.get("proposal"))

        from waldur_core.checklist import filters as checklist_filters
        from waldur_core.structure import filters as structure_filters
        from waldur_mastermind.marketplace.catalog import (
            api_extensions as catalog_api_extensions,
        )
        from waldur_mastermind.marketplace.orders import (
            api_extensions as orders_api_extensions,
        )
        from waldur_mastermind.marketplace.resources import (
            api_extensions as resources_api_extensions,
        )
        from waldur_mastermind.proposal import filters as proposal_filters
        from waldur_mastermind.proposal import serializers as proposal_serializers
        from waldur_mastermind.proposal import (
            structure_hooks as proposal_structure_hooks,
        )

        proposal_structure_hooks.register_structure_hooks()
        filter_contributions.register(
            structure_filters.CustomerFilter,
            proposal_filters.CUSTOMER_CALL_MANAGING_ORGANISATION,
        )
        filter_contributions.register(
            checklist_filters.ChecklistFilter,
            proposal_filters.CHECKLIST_FORM_TEMPLATES,
        )
        filter_contributions.register(
            catalog_api_extensions.OfferingFilter,
            proposal_filters.OFFERING_PROPOSAL_FILTERS,
        )
        filter_contributions.register(
            orders_api_extensions.OrderFilter,
            proposal_filters.ORDER_AWARD_FILTER,
        )
        # The resources a provider delivers for awards.
        filter_contributions.register(
            resources_api_extensions.ResourceFilter,
            proposal_filters.RESOURCE_AWARD_FILTERS,
        )
        contributions.register(
            resources_api_extensions.ResourceSerializer, order_link.RESOURCE_AWARD
        )
        contributions.register(
            structure_serializers.CustomerSerializer,
            proposal_serializers.CUSTOMER_CALL_MANAGING_ORGANISATION,
        )
        contributions.register(
            catalog_api_extensions.PublicOfferingDetailsSerializer,
            proposal_serializers.OFFERING_OPEN_FOR_PROPOSALS,
        )
