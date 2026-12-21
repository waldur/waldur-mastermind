from django.urls import reverse
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, reviewer_standing
from waldur_mastermind.proposal.enums import (
    AssignmentItemStatuses,
    CallStates,
    COIStatuses,
)
from waldur_mastermind.proposal.tests import factories


class WithdrawDisclosureTest(test.APITestCase):
    def setUp(self):
        manager_org = factories.CallManagingOrganisationFactory()
        self.call = factories.CallFactory(manager=manager_org, state=CallStates.ACTIVE)

        self.expert = structure_factories.UserFactory()
        self.profile = factories.ReviewerProfileFactory(user=self.expert)
        self.disclosure = factories.COIDisclosureFormFactory(
            reviewer=self.profile, call=self.call, certified=True
        )

        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.call_manager = structure_factories.UserFactory()
        UserRole.objects.create(
            user=self.call_manager,
            role=CallRole.MANAGER,
            scope=self.call,
            is_active=True,
        )
        self.other_expert = structure_factories.UserFactory()
        factories.ReviewerProfileFactory(user=self.other_expert)
        self.staff = structure_factories.UserFactory(is_staff=True)

    def url(self, disclosure=None):
        disclosure = disclosure or self.disclosure
        return reverse("coi-disclosure-withdraw", kwargs={"uuid": disclosure.uuid.hex})

    def withdraw(self, user):
        self.client.force_authenticate(user)
        return self.client.post(self.url())

    def test_expert_withdraws_own_disclosure_and_it_stays_on_record(self):
        response = self.withdraw(self.expert)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["is_current"])
        self.assertIsNotNone(response.data["withdrawn_at"])

        self.disclosure.refresh_from_db()
        self.assertFalse(self.disclosure.is_current)
        self.assertIsNotNone(self.disclosure.withdrawn_at)

        response = self.client.get(
            reverse("coi-disclosure-detail", kwargs={"uuid": self.disclosure.uuid.hex})
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["is_current"])

    def test_call_manager_still_sees_a_withdrawn_disclosure(self):
        self.withdraw(self.expert)
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(
            reverse("coi-disclosure-list"), {"call_uuid": self.call.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = {row["uuid"]: row for row in response.data}
        self.assertIsNotNone(rows[self.disclosure.uuid.hex]["withdrawn_at"])

    def test_withdrawing_twice_is_refused_and_keeps_the_first_time(self):
        self.withdraw(self.expert)
        self.disclosure.refresh_from_db()
        withdrawn_at = self.disclosure.withdrawn_at

        response = self.withdraw(self.expert)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.disclosure.refresh_from_db()
        self.assertEqual(self.disclosure.withdrawn_at, withdrawn_at)

    def test_another_expert_cannot_withdraw_it(self):
        response = self.withdraw(self.other_expert)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assert_untouched()

    def test_call_manager_cannot_withdraw_it(self):
        response = self.withdraw(self.call_manager)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_untouched()

    def test_staff_cannot_withdraw_it(self):
        response = self.withdraw(self.staff)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_untouched()

    def test_anonymous_cannot_withdraw_it(self):
        response = self.client.post(self.url())
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assert_untouched()

    def test_disclosures_are_still_not_editable(self):
        self.client.force_authenticate(self.expert)
        detail = reverse(
            "coi-disclosure-detail", kwargs={"uuid": self.disclosure.uuid.hex}
        )
        self.assertEqual(
            self.client.patch(detail, {"is_current": True}).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )
        self.assertEqual(
            self.client.delete(detail).status_code,
            status.HTTP_405_METHOD_NOT_ALLOWED,
        )

    @override_config(COI_DISCLOSURE_REQUIRED=True)
    def test_withdrawn_disclosure_no_longer_admits_review(self):
        reviewer_standing.ensure_coi_disclosed(self.expert, self.call)

        self.withdraw(self.expert)
        with self.assertRaises(ValidationError):
            reviewer_standing.ensure_coi_disclosed(self.expert, self.call)

        factories.COIDisclosureFormFactory(
            reviewer=self.profile, call=self.call, certified=True
        )
        reviewer_standing.ensure_coi_disclosed(self.expert, self.call)

    def test_withdrawing_leaves_recorded_conflicts_and_assignments(self):
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.call)
        )
        coi = factories.ConflictOfInterestFactory(
            reviewer=self.profile, proposal=proposal, status=COIStatuses.RECUSED
        )
        entry = factories.CallReviewerPoolFactory(call=self.call, reviewer=self.profile)
        batch = factories.AssignmentBatchFactory(
            call=self.call, reviewer_pool_entry=entry
        )
        item = factories.AssignmentItemFactory(
            batch=batch,
            proposal=proposal,
            status=AssignmentItemStatuses.COI_BLOCKED,
            has_coi=True,
        )
        item.coi_records.add(coi)

        response = self.withdraw(self.expert)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        coi.refresh_from_db()
        item.refresh_from_db()
        self.assertEqual(coi.status, COIStatuses.RECUSED)
        self.assertEqual(item.status, AssignmentItemStatuses.COI_BLOCKED)
        self.assertTrue(item.has_coi)
        self.assertEqual(list(item.coi_records.all()), [coi])

    def assert_untouched(self):
        self.disclosure.refresh_from_db()
        self.assertTrue(self.disclosure.is_current)
        self.assertIsNone(self.disclosure.withdrawn_at)
        self.assertTrue(
            models.COIDisclosureForm.objects.filter(pk=self.disclosure.pk).exists()
        )
