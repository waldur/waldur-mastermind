"""An evaluator role's holder checks a proposal for a conflict of interest,
and reports one (waldur/waldur-mastermind#1536).

The EuroHPC Peer Review Office: the rapporteur checks the proposal, then
confirms having no conflict or reports one; once reported, the rapporteur no
longer has access to the proposal.
"""

from django.core import mail
from django.test import override_settings
from rest_framework import status, test

from waldur_core.core.models import Notification
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import assignments, models
from waldur_mastermind.proposal.enums import (
    COIDetectionMethods,
    COIStatuses,
    COITypes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    ASSIGNMENTS_URL,
    EvaluatorRoleTestMixin,
)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class ConflictReportTest(EvaluatorRoleTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.external = self.any_user_role()
        self.step.assigns_roles.set([self.external])
        self.step.requires_coi_confirmation = True
        self.step.save()
        self.reach_assignment_step()
        self.holder = structure_factories.UserFactory()
        response = self.assign(self.holder, role=self.external)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assignment_uuid = response.data["uuid"]
        Notification.objects.update_or_create(
            key="proposal.conflict_reported", defaults={"enabled": True}
        )

    def act(self, action, user=None, data=None):
        self.client.force_authenticate(user or self.holder)
        return self.client.post(
            f"{ASSIGNMENTS_URL}{self.assignment_uuid}/{action}/", data or {}
        )

    def report(self, user=None, **data):
        return self.act(
            "report_conflict",
            user,
            {
                "coi_type": COITypes.REL_SUPERVISOR,
                "description": "The PI is my former PhD student.",
                **data,
            },
        )

    def row(self, user=None):
        self.client.force_authenticate(user or self.holder)
        return self.client.get(f"{ASSIGNMENTS_URL}{self.assignment_uuid}/").data

    # -- the conflict check -------------------------------------------------

    def test_the_holder_checks_the_proposal_before_it_opens(self):
        self.proposal.project_summary = "Climate models at exascale."
        self.proposal.save()
        models.CallApplicantVisibilityConfig.objects.update_or_create(
            call=self.call,
            defaults={"expose_full_name": True, "expose_organization": False},
        )
        check = self.row()["conflict_check"]
        self.assertEqual(check["proposal_name"], self.proposal.name)
        self.assertEqual(check["project_summary"], "Climate models at exascale.")
        self.assertTrue(check["applicants"])
        for applicant in check["applicants"]:
            self.assertIn("full_name", applicant)
            # Not what the call keeps from its evaluators.
            self.assertNotIn("organization", applicant)
        self.assertFalse(self.can_read(self.holder))

    def test_no_check_once_confirmed(self):
        self.assertEqual(self.act("confirm_no_conflict").status_code, 200)
        self.assertIsNone(self.row()["conflict_check"])

    # -- reporting ----------------------------------------------------------

    def test_the_holder_reports_a_conflict_without_a_reviewer_profile(self):
        response = self.report()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["has_standing_conflict"])
        self.assertIsNone(response.data["conflict_check"])

        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.assertEqual(coi.user, self.holder)
        self.assertIsNone(coi.reviewer)
        self.assertEqual(coi.status, COIStatuses.PENDING)
        self.assertEqual(coi.detection_method, COIDetectionMethods.SELF_DISCLOSED)
        self.assertEqual(coi.evidence_description, "The PI is my former PhD student.")

        # Nor can they confirm having none while it stands.
        self.assertEqual(
            self.act("confirm_no_conflict").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertFalse(self.can_read(self.holder))

    def test_the_call_managers_are_told(self):
        mail.outbox.clear()
        self.report()
        subjects = [m.subject for m in mail.outbox]
        self.assertIn(f"Conflict of interest reported: {self.proposal.name}", subjects)
        message = next(m for m in mail.outbox if "Conflict of interest" in m.subject)
        self.assertIn(self.manager.email, message.to + message.bcc)
        self.assertIn("former PhD student", message.body)

    def test_a_conflict_found_after_confirming_closes_the_proposal(self):
        self.assertEqual(self.act("confirm_no_conflict").status_code, 200)
        self.assertTrue(self.can_read(self.holder))
        self.assertEqual(self.report().status_code, status.HTTP_200_OK)
        self.assertFalse(self.can_read(self.holder))

    def test_a_holder_with_a_profile_reports_against_it(self):
        profile = factories.ReviewerProfileFactory(user=self.holder)
        self.report()
        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.assertEqual(coi.reviewer, profile)
        self.assertEqual(coi.user, self.holder)

    def test_only_the_holder_reports(self):
        self.assertEqual(
            self.report(user=self.manager).status_code, status.HTTP_403_FORBIDDEN
        )
        self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_reported_once(self):
        self.report()
        self.assertEqual(self.report().status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(models.ConflictOfInterest.objects.count(), 1)

    # -- the managers settle it ---------------------------------------------

    def settle(self, action):
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.client.force_authenticate(self.manager)
        return self.client.post(
            factories.ConflictOfInterestFactory.get_url(coi, action),
            {
                "status": {"recuse": COIStatuses.RECUSED, "dismiss": "dismissed"}[
                    action
                ],
                "review_notes": "Checked.",
            },
        )

    def test_recusing_revokes_the_role(self):
        self.report()
        response = self.settle("recuse")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        assignment = models.ProposalRoleAssignment.objects.get(
            uuid=self.assignment_uuid
        )
        self.assertIsNotNone(assignment.revoked_at)
        self.assertFalse(self.can_read(self.holder))

    def test_dismissing_gives_the_role_back_once_confirmed(self):
        self.report()
        response = self.settle("dismiss")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.act("confirm_no_conflict").status_code, 200)
        self.assertTrue(self.can_read(self.holder))

    def test_the_conflict_reads_as_the_holders(self):
        self.report()
        self.client.force_authenticate(self.manager)
        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        data = self.client.get(factories.ConflictOfInterestFactory.get_url(coi)).data
        self.assertEqual(data["reviewer_name"], self.holder.full_name)
        self.assertEqual(data["user_uuid"], self.holder.uuid.hex)
        self.assertIsNone(data["reviewer_uuid"])

    def test_the_conflict_follows_the_holder_into_the_reviewer_pool(self):
        # Reported with no reviewer profile, then a profile and a place in
        # the call's pool: the conflict still keeps the proposal from them.
        self.report()
        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        profile = factories.ReviewerProfileFactory(user=self.holder)
        entry = factories.CallReviewerPoolFactory(call=self.call, reviewer=profile)
        entry = models.CallReviewerPool.objects.get(pk=entry.pk)

        new_items, _ = assignments.find_new_items(entry, [self.proposal])

        self.assertEqual(new_items, [(self.proposal, [coi])])

    def test_recusing_rejects_a_review_in_progress_without_a_profile(self):
        review = factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=self.holder,
            state=models.Review.States.IN_REVIEW,
        )
        self.report()
        self.assertEqual(self.settle("recuse").status_code, status.HTTP_200_OK)
        review.refresh_from_db()
        self.assertEqual(review.state, models.Review.States.REJECTED)

    def test_the_conflict_outlives_the_reviewer_profile(self):
        profile = factories.ReviewerProfileFactory(user=self.holder)
        self.report()
        coi = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.assertEqual(coi.reviewer, profile)

        profile.delete()

        coi.refresh_from_db()
        self.assertIsNone(coi.reviewer)
        self.assertEqual(coi.user, self.holder)
        self.assertEqual(
            self.act("confirm_no_conflict").status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_the_managers_find_it_by_the_holders_name(self):
        self.report()
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ConflictOfInterestFactory.get_list_url(),
            {"reviewer_name": self.holder.full_name},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [row["user_uuid"] for row in response.data], [self.holder.uuid.hex]
        )
