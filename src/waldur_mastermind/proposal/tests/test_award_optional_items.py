"""Items of an award the applicant may decline while accepting the rest.

A call offering marked ``optional_to_accept`` (application support, say) lets
the applicant decline what is awarded on it in the award response. A declined
item is not provisioned, hands its share back to the call's budget, and is
told to the call's and the offering's managers; declining the award itself
still cancels the proposal.
"""

from unittest import mock

from django.core import mail
from rest_framework import status, test

from waldur_core.core.tests.helpers import enable_notifications, mailed_addresses
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.proposal import (
    budgets,
    exports,
    models,
    offering_impact,
    tasks,
    utils,
)
from waldur_mastermind.proposal.enums import (
    AWARD_RESPONSE_KEY,
    AwardedItemResponses,
    ProposalStates,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_awarded_resources import (
    AwardedResourcesBase,
)


class OptionalAwardBase(AwardedResourcesBase):
    """A proposal awarded resources on one offering and support on another,
    the support optional to accept, now at its award response."""

    def setUp(self):
        super().setUp()
        self.support_offering = self.other_offering
        self.support_requested_offering = self.other_requested_offering
        self.support_requested_offering.optional_to_accept = True
        self.support_requested_offering.save(update_fields=["optional_to_accept"])
        factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.support_requested_offering,
            resource=None,
            limits={"cpu": 10},
            attributes={"name": "support"},
        )
        factories.CallWorkflowStepFactory(
            call=self.call, step=AWARD_RESPONSE_KEY, is_enabled=True
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step=AWARD_RESPONSE_KEY,
            status=WorkflowStepInstanceStatuses.PENDING,
        )
        self._start_allocation()
        self._decide()
        self.assertEqual(self.proposal.workflow_step, AWARD_RESPONSE_KEY)
        self.main_item = self.proposal.awarded_resources.get(
            requested_offering=self.requested_offering
        )
        self.support_item = self.proposal.awarded_resources.get(
            requested_offering=self.support_requested_offering
        )

    def _respond(self, outcome=WorkflowStepOutcomes.ACCEPTED, declined=(), user=None):
        self.client.force_authenticate(user or self.applicant)
        step = self.proposal.workflow_step_instances.get(step=AWARD_RESPONSE_KEY)
        return self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="complete_workflow_step"
            ),
            {
                "step_uuid": step.uuid.hex,
                "outcome": outcome,
                "declined_awarded_resources": [item.uuid.hex for item in declined],
            },
            format="json",
        )

    def _provisioned_offerings(self):
        self.proposal.refresh_from_db()
        return set(
            marketplace_models.Resource.objects.filter(
                project=self.proposal.project
            ).values_list("offering_id", flat=True)
        )


class DeclineOptionalItemTest(OptionalAwardBase):
    def test_accepting_resources_and_declining_support_provisions_resources_only(
        self,
    ):
        response = self._respond(declined=[self.support_item])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)
        self.assertEqual(self._provisioned_offerings(), {self.offering.id})
        self.support_item.refresh_from_db()
        self.assertEqual(
            self.support_item.applicant_response, AwardedItemResponses.DECLINED
        )
        self.assertIsNone(self.support_item.resource)
        self.assertEqual(self.support_item.provision_error, "")

    def test_accepting_everything_provisions_everything(self):
        response = self._respond()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self._provisioned_offerings(),
            {self.offering.id, self.support_offering.id},
        )
        self.support_item.refresh_from_db()
        self.assertEqual(
            self.support_item.applicant_response, AwardedItemResponses.ACCEPTED
        )
        # Nobody was asked about an item that is not optional.
        self.main_item.refresh_from_db()
        self.assertEqual(self.main_item.applicant_response, "")

    def test_declining_the_award_still_cancels_the_proposal(self):
        response = self._respond(outcome=WorkflowStepOutcomes.DECLINED)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.CANCELED)
        self.assertIsNone(self.proposal.project)

    def test_items_are_not_named_when_declining_the_award(self):
        response = self._respond(
            outcome=WorkflowStepOutcomes.DECLINED, declined=[self.support_item]
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)

    def test_an_item_that_is_not_optional_cannot_be_declined(self):
        response = self._respond(declined=[self.main_item])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.support_item.refresh_from_db()
        self.assertEqual(self.support_item.applicant_response, "")

    def test_declining_every_item_is_declining_the_award(self):
        self.requested_offering.optional_to_accept = True
        self.requested_offering.save(update_fields=["optional_to_accept"])

        response = self._respond(declined=[self.main_item, self.support_item])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)

    def test_a_declined_item_is_not_ordered_again_by_hand(self):
        self._respond(declined=[self.support_item])

        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="provision_awarded_item"
            ),
            {"awarded_resource_uuid": self.support_item.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_the_answer_is_shown_with_the_award(self):
        self._respond(declined=[self.support_item])

        self.client.force_authenticate(self.applicant)
        response = self.client.get(self._list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        by_uuid = {row["uuid"]: row for row in response.data}
        support = by_uuid[self.support_item.uuid.hex]
        self.assertEqual(support["applicant_response"], AwardedItemResponses.DECLINED)
        self.assertTrue(support["requested_offering"]["optional_to_accept"])
        self.assertEqual(by_uuid[self.main_item.uuid.hex]["applicant_response"], "")

    def test_a_declined_item_hands_its_share_back_to_the_budget(self):
        self._respond(declined=[self.support_item])

        counted = set(budgets.awarded_items().values_list("pk", flat=True))

        self.assertIn(self.main_item.pk, counted)
        self.assertNotIn(self.support_item.pk, counted)

    def test_a_declined_item_does_not_set_the_project_length(self):
        self._respond(declined=[self.support_item])
        months = {self.main_item.pk: 12, self.support_item.pk: 36}

        with (
            mock.patch.object(utils, "_is_prepaid", return_value=True),
            mock.patch.object(
                utils, "requested_months", side_effect=lambda item: months[item.pk]
            ),
        ):
            self.assertEqual(utils.get_awarded_duration_months(self.proposal), 12)

    def test_a_declined_item_does_not_hold_its_offering_back(self):
        self._respond(declined=[self.support_item])

        impact = offering_impact.call_impact(offering=self.support_offering)

        self.assertEqual(impact.waiting_proposals, 0)

    def test_a_declined_item_does_not_count_in_the_naming_of_its_siblings(self):
        self._respond(declined=[self.support_item])
        sibling = models.AwardedResource.objects.create(
            proposal=self.proposal,
            requested_offering=self.support_requested_offering,
            limits={"cpu": 5},
        )

        self.assertIsNone(utils.award_item_index(sibling))

    def test_an_offering_with_declined_items_stays_optional(self):
        self._respond(declined=[self.support_item])

        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            factories.RequestedOfferingFactory.get_url(
                self.call, self.support_requested_offering
            )
            + "optional_to_accept/",
            {"optional_to_accept": False},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.support_requested_offering.refresh_from_db()
        self.assertTrue(self.support_requested_offering.optional_to_accept)


class NoOptionalItemTest(AwardedResourcesBase):
    """An applicant with nothing optional answers the step as before."""

    def test_accepting_without_naming_items_provisions_the_award(self):
        factories.CallWorkflowStepFactory(
            call=self.call, step=AWARD_RESPONSE_KEY, is_enabled=True
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step=AWARD_RESPONSE_KEY,
            status=WorkflowStepInstanceStatuses.PENDING,
        )
        self._start_allocation()
        self._decide()
        step = self.proposal.workflow_step_instances.get(step=AWARD_RESPONSE_KEY)

        self.client.force_authenticate(self.applicant)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="complete_workflow_step"
            ),
            {"step_uuid": step.uuid.hex, "outcome": WorkflowStepOutcomes.ACCEPTED},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)
        self.assertEqual(self._awarded().applicant_response, "")

    def test_items_cannot_be_declined_on_another_step(self):
        self._start_allocation()
        self._awarded()
        self.client.force_authenticate(self.call_manager)

        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="complete_workflow_step"
            ),
            {
                "step_uuid": self._allocation_instance().uuid.hex,
                "outcome": WorkflowStepOutcomes.APPROVED,
                "declined_awarded_resources": [self._awarded().uuid.hex],
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class DeclinedItemNotificationTest(OptionalAwardBase):
    def test_call_and_offering_managers_are_told(self):
        enable_notifications("proposal.award_items_declined")
        offering_manager = structure_factories.UserFactory()
        self.support_offering.add_user(offering_manager, OfferingRole.MANAGER)

        with self.captureOnCommitCallbacks(execute=True):
            with mock.patch.object(tasks.notify_award_items_declined, "delay") as delay:
                self._respond(declined=[self.support_item])
        delay.assert_called_once_with(self.proposal.uuid.hex)

        mail.outbox.clear()
        tasks.notify_award_items_declined(self.proposal.uuid.hex)

        self.assertEqual(
            sorted(mailed_addresses(mail.outbox)),
            sorted([self.call_manager.email, offering_manager.email]),
        )
        self.assertIn(self.support_offering.name, mail.outbox[0].subject)

    def test_nobody_is_told_when_nothing_is_declined(self):
        with self.captureOnCommitCallbacks(execute=True):
            with mock.patch.object(tasks.notify_award_items_declined, "delay") as delay:
                self._respond()

        delay.assert_not_called()


class ExportTest(OptionalAwardBase):
    def _rows(self):
        schema = exports.CallExportSchema(self.call)
        return list(exports.proposal_rows(schema, exports.proposal_queryset(self.call)))

    def test_the_export_names_what_the_applicant_declined(self):
        self._respond(declined=[self.support_item])

        header, *rows = self._rows()

        column = header.index(exports.DECLINED_HEADER)
        (row,) = [r for r in rows if r[0] == self.proposal.slug]
        self.assertEqual(row[column], self.support_offering.name)

    def test_a_call_without_optional_offerings_keeps_its_export_shape(self):
        models.RequestedOffering.objects.filter(call=self.call).update(
            optional_to_accept=False
        )

        header, *_rows = self._rows()

        self.assertNotIn(exports.DECLINED_HEADER, header)


class OptionalToAcceptSettingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.requested_offering = self.fixture.requested_offering_accepted

    def _set(self, user, value):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.RequestedOfferingFactory.get_url(
                self.call, self.requested_offering
            )
            + "optional_to_accept/",
            {"optional_to_accept": value},
        )

    def test_call_manager_marks_an_accepted_offering_optional(self):
        response = self._set(self.fixture.call_manager, True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["optional_to_accept"])
        self.requested_offering.refresh_from_db()
        self.assertTrue(self.requested_offering.optional_to_accept)

    def test_an_unrelated_user_cannot_set_it(self):
        response = self._set(structure_factories.UserFactory(), True)

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.requested_offering.refresh_from_db()
        self.assertFalse(self.requested_offering.optional_to_accept)
