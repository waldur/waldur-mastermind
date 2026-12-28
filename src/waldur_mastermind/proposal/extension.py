from datetime import timedelta

from waldur_core.configuration.groups import declared_in
from waldur_core.core import WaldurExtension
from waldur_mastermind.proposal import settings_groups


class ProposalExtension(WaldurExtension):
    @staticmethod
    def django_app():
        return "waldur_mastermind.proposal"

    @staticmethod
    def settings_groups():
        return declared_in(settings_groups)

    @staticmethod
    def is_assembly():
        return True

    @staticmethod
    def django_urls():
        from .urls import urlpatterns

        return urlpatterns

    @staticmethod
    def rest_urls():
        from .urls import register_in

        return register_in

    @staticmethod
    def celery_tasks():
        return {
            "resume-stale-bulk-step-decisions": {
                "task": "waldur_mastermind.proposal.resume_stale_bulk_step_decisions",
                "schedule": timedelta(minutes=5),
                "args": (),
            },
            "proposals-for-ended-rounds-should-be-cancelled": {
                "task": "waldur_mastermind.proposal.proposals_for_ended_rounds_should_be_cancelled",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "expired-reviews-should-be-cancelled": {
                "task": "waldur_mastermind.proposal.expired_reviews_should_be_cancelled",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "notify-offering-teams-on-round-start": {
                "task": "waldur_mastermind.proposal.notify_offering_teams_on_round_start",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "send-offering-team-digests": {
                "task": "waldur_mastermind.proposal.send_offering_team_digests",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "notify_reviewer_on_round_start": {
                "task": "waldur_mastermind.proposal.notify_reviewer_on_round_start",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "notify_manager_on_round_cutoff": {
                "task": "waldur_mastermind.proposal.notify_manager_on_round_cutoff",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "notify-proposal-creator-on-submission-deadline-approaching": {
                "task": "waldur_mastermind.proposal.notify_proposal_creator_on_submission_deadline_approaching",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "notify-reviewer-on-review-deadline-approaching": {
                "task": "waldur_mastermind.proposal.notify_reviewer_on_review_deadline_approaching",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "mark-expired-assignment-batches": {
                "task": "waldur_mastermind.proposal.mark_expired_assignment_batches",
                "schedule": timedelta(minutes=15),
                "args": (),
            },
            "start-evaluation-for-closed-rounds": {
                "task": "waldur_mastermind.proposal.start_evaluation_for_closed_rounds",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "mark-expired-reviewer-pool-invitations": {
                "task": "waldur_mastermind.proposal.mark_expired_reviewer_pool_invitations",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "mark-expired-workflow-steps": {
                "task": "waldur_mastermind.proposal.mark_expired_workflow_steps",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "open-due-final-reports": {
                "task": "waldur_mastermind.proposal.open_due_final_reports",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "resume-work-after-archive": {
                "task": "waldur_mastermind.proposal.resume_work_after_archive",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "lapse-change-requests": {
                "task": "waldur_mastermind.proposal.lapse_change_requests",
                "schedule": timedelta(hours=1),
                "args": (),
            },
            "send-workflow-step-deadline-reminders": {
                "task": "waldur_mastermind.proposal.send_workflow_step_deadline_reminders",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "send-assignment-expiry-reminders": {
                "task": "waldur_mastermind.proposal.send_assignment_expiry_reminders",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "send-round-report-reminders": {
                "task": "waldur_mastermind.proposal.send_round_report_reminders",
                "schedule": timedelta(hours=24),
                "args": (),
            },
            "notify-managers-of-expired-batches": {
                "task": "waldur_mastermind.proposal.notify_managers_of_expired_batches",
                "schedule": timedelta(minutes=30),
                "args": (),
            },
            "close-stale-step-discussions": {
                "task": "waldur_mastermind.proposal.close_stale_step_discussions",
                "schedule": timedelta(hours=24),
                "args": (),
            },
        }
