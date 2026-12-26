"""A call offering a proposal may request once
(``RequestedOffering.single_request_per_proposal``): a second request or awarded item is refused, and so is submitting several."""

from django.core.exceptions import ValidationError
from rest_framework import status, test

from waldur_core.core.tests.concurrency import run_concurrently
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_transfer,
    change_requests,
    models,
    serializers,
    utils,
)
from waldur_mastermind.proposal.enums import (
    CallStates,
    ChangeRequestParts,
    ProposalStates,
    RequestedOfferingStates,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_awarded_resources import (
    AwardedResourcesBase,
)

FIELD = "single_request_per_proposal"


class SingleRequestMixin:
    client: test.APIClient

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.state = CallStates.ACTIVE
        self.call.save(update_fields=["state"])
        self.proposal = self.fixture.proposal
        self.proposal.requestedresource_set.all().delete()
        self.limited = factories.RequestedOfferingFactory(
            call=self.call,
            state=RequestedOfferingStates.ACCEPTED,
            single_request_per_proposal=True,
        )
        self.other = factories.RequestedOfferingFactory(
            call=self.call, state=RequestedOfferingStates.ACCEPTED
        )
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(self.staff)

    def add(self, requested_offering, proposal=None):
        return factories.RequestedResourceFactory(
            proposal=proposal or self.proposal, requested_offering=requested_offering
        )

    def request(self, requested_offering):
        return self.client.post(
            factories.RequestedResourceFactory.get_list_url(self.proposal),
            {"requested_offering_uuid": requested_offering.uuid.hex},
            format="json",
        )

    def switch(self, requested_offering, value, user=None):
        self.client.force_authenticate(user or self.staff)
        return self.client.post(
            factories.CallFactory.get_protected_url(self.call)
            + f"offerings/{requested_offering.uuid.hex}/{FIELD}/",
            {FIELD: value},
            format="json",
        )


class SingleRequestBase(SingleRequestMixin, test.APITestCase):
    pass


# APITransactionTestCase required: two connections see each other's commits.
class ConcurrentRequestTest(SingleRequestMixin, test.APITransactionTestCase):
    def _post(self, statuses):
        client = test.APIClient()
        client.force_authenticate(self.staff)
        response = client.post(
            factories.RequestedResourceFactory.get_list_url(self.proposal),
            {"requested_offering_uuid": self.limited.uuid.hex},
            format="json",
        )
        statuses.append(response.status_code)

    def test_only_one_of_two_requests_made_at_once_succeeds(self):
        statuses = []

        run_concurrently(lambda: self._post(statuses), lambda: self._post(statuses))

        self.assertEqual(sorted(statuses), [201, 400])
        self.assertEqual(self.proposal.requestedresource_set.count(), 1)


class RequestTest(SingleRequestBase):
    def test_a_second_request_is_refused_naming_the_offering(self):
        self.assertEqual(self.request(self.limited).status_code, 201)

        response = self.request(self.limited)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            self.limited.offering.name, str(response.data["requested_offering_uuid"])
        )
        self.assertEqual(self.proposal.requestedresource_set.count(), 1)

    def test_other_offerings_are_not_limited(self):
        self.request(self.limited)

        self.assertEqual(self.request(self.other).status_code, 201)
        self.assertEqual(self.request(self.other).status_code, 201)

    def test_another_proposal_requests_it_too(self):
        self.add(self.limited, factories.ProposalFactory(round=self.fixture.round))

        self.assertEqual(self.request(self.limited).status_code, 201)

    def test_two_templates_of_the_offering_are_two_requests(self):
        templates = [
            factories.CallResourceTemplateFactory(
                call=self.call, requested_offering=self.limited, name=name
            )
            for name in ("Small", "Large")
        ]
        responses = [
            self.client.post(
                factories.RequestedResourceFactory.get_list_url(self.proposal),
                {"call_resource_template_uuid": template.uuid.hex},
                format="json",
            )
            for template in templates
        ]

        self.assertEqual([r.status_code for r in responses], [201, 400])
        self.assertIn("call_resource_template_uuid", responses[1].data)

    def test_a_request_is_not_moved_onto_it(self):
        self.add(self.limited)
        request = self.add(self.other)

        response = self.client.patch(
            factories.RequestedResourceFactory.get_url(self.proposal, request),
            {"requested_offering_uuid": self.limited.uuid.hex},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            self.limited.offering.name, str(response.data["requested_offering_uuid"])
        )
        request.refresh_from_db()
        self.assertEqual(request.requested_offering, self.other)


class SubmitTest(SingleRequestBase):
    def test_can_submit_names_the_offering(self):
        self.add(self.limited)
        self.assertIsNone(self.proposal.repeated_single_requests_error())
        self.add(self.limited)
        self.proposal.refresh_from_db()

        self.assertIn(
            self.limited.offering.name, self.proposal.repeated_single_requests_error()
        )
        self.assertFalse(self.proposal.can_submit()[0])

    def test_submission_is_refused(self):
        self.add(self.limited)
        self.add(self.limited)

        response = self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="submit")
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)

    def test_requests_made_before_the_limit_do_not_block_later_changes(self):
        self.add(self.limited)
        self.add(self.limited)
        self.proposal.state = ProposalStates.ACCEPTED

        _, error = self.proposal.can_submit(run_registered_checks=False)

        self.assertNotIn(self.limited.offering.name, str(error))

    def test_another_provider_is_not_told_the_offering(self):
        self.add(self.limited)
        self.add(self.limited)
        self.add(self.other)
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save(update_fields=["state"])
        self.limited.rounds.set([factories.RoundFactory(call=self.call)])
        manager = structure_factories.UserFactory()
        self.other.offering.add_user(manager, OfferingRole.MANAGER)
        url = factories.ProposalFactory.get_url(self.proposal)

        staff_error = self.client.get(url).data["can_submit"]["error"]
        self.client.force_authenticate(manager)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn(self.limited.offering.name, staff_error)
        self.assertFalse(response.data["can_submit"]["can_submit"])
        self.assertNotIn(
            self.limited.offering.name, response.data["can_submit"]["error"]
        )

    def test_changes_to_the_requests_keep_the_limit(self):
        self.add(self.limited)
        self.add(self.limited)
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save(update_fields=["state"])

        allowed, error = self.proposal.can_submit_changes(
            {ChangeRequestParts.RESOURCES}
        )

        self.assertFalse(allowed)
        self.assertIn(self.limited.offering.name, str(error))

    def test_requests_fixed_by_an_offering_step_are_not_held_against_it(self):
        self.add(self.limited)
        self.add(self.limited)
        factories.CallWorkflowStepFactory(call=self.call, step="technical_assessment")
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal, step="technical_assessment"
        )
        models.StepContribution.objects.create(
            proposal_step=instance, requested_offering=self.limited
        )

        self.assertTrue(change_requests.has_offering_slots(self.proposal))
        self.assertIsNone(self.proposal.changed_single_requests_error())


class SwitchTest(SingleRequestBase):
    def test_a_call_manager_switches_it_after_the_provider_accepted(self):
        response = self.switch(self.other, True, user=self.fixture.call_manager)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data[FIELD])
        self.other.refresh_from_db()
        self.assertTrue(self.other.single_request_per_proposal)

    def test_others_do_not(self):
        for user in (self.fixture.proposal_creator, structure_factories.UserFactory()):
            response = self.switch(self.limited, False, user=user)
            self.assertIn(response.status_code, (403, 404))
        self.limited.refresh_from_db()
        self.assertTrue(self.limited.single_request_per_proposal)

    def test_it_is_refused_while_a_draft_holds_several(self):
        self.add(self.other)
        self.add(self.other)

        response = self.switch(self.other, True)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(self.other.offering.name, str(response.data[FIELD]))
        self.other.refresh_from_db()
        self.assertFalse(self.other.single_request_per_proposal)

    def test_drafts_with_one_each_and_submitted_proposals_do_not_block_it(self):
        self.add(self.other)
        self.add(self.limited)
        submitted = factories.ProposalFactory(
            round=self.fixture.round, state=ProposalStates.IN_REVIEW
        )
        self.add(self.other, submitted)
        self.add(self.other, submitted)

        self.assertEqual(self.switch(self.other, True).status_code, 200)

    def test_the_admin_form_checks_it_too(self):
        self.add(self.other)
        self.add(self.other)
        self.other.single_request_per_proposal = True

        with self.assertRaises(ValidationError) as raised:
            self.other.full_clean()

        self.assertIn(FIELD, raised.exception.message_dict)
        self.limited.full_clean()

    def test_the_providers_decision_made_meanwhile_is_kept(self):
        """Accepted between reading the offering and saving the setting."""
        self.other.state = RequestedOfferingStates.REQUESTED
        self.other.save(update_fields=["state"])
        stale = models.RequestedOffering.objects.get(pk=self.other.pk)
        models.RequestedOffering.objects.filter(pk=self.other.pk).update(
            state=RequestedOfferingStates.ACCEPTED, approved_by=self.staff
        )
        serializer = serializers.RequestedOfferingSingleRequestSerializer(
            stale, data={FIELD: True}
        )
        serializer.is_valid(raise_exception=True)

        serializer.save()

        self.other.refresh_from_db()
        self.assertTrue(self.other.single_request_per_proposal)
        self.assertEqual(self.other.state, RequestedOfferingStates.ACCEPTED)
        self.assertEqual(self.other.approved_by, self.staff)

    def test_a_template_is_not_moved_onto_it_while_drafts_request_it(self):
        self.add(self.limited)
        template = factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.other
        )
        request = factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.other,
            call_resource_template=template,
        )
        url = (
            factories.CallFactory.get_protected_url(self.call)
            + f"resource_templates/{template.uuid.hex}/"
        )
        offering_url = (
            factories.CallFactory.get_protected_url(self.call)
            + f"offerings/{self.limited.uuid.hex}/"
        )
        payload = {
            "name": template.name,
            "requested_offering": offering_url,
            "attributes": {},
            "limits": {},
        }

        response = self.client.patch(url, payload, format="json")

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn(self.limited.offering.name, str(response.data))
        request.refresh_from_db()
        self.assertEqual(request.requested_offering, self.other)

        self.proposal.requestedresource_set.exclude(pk=request.pk).delete()
        response = self.client.patch(url, payload, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_the_offering_form_checks_it_too(self):
        self.other.state = RequestedOfferingStates.REQUESTED
        self.other.save(update_fields=["state"])
        self.add(self.other)
        self.add(self.other)

        response = self.client.patch(
            factories.RequestedOfferingFactory.get_url(self.call, self.other),
            {FIELD: True},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(FIELD, response.data)

    def test_an_archived_call_keeps_it(self):
        self.call.state = CallStates.ARCHIVED
        self.call.save(update_fields=["state"])

        self.assertEqual(self.switch(self.limited, False).status_code, 409)

    def test_a_copied_call_keeps_it(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)

        self.assertTrue(
            copy.requestedoffering_set.get(
                offering=self.limited.offering
            ).single_request_per_proposal
        )
        self.assertFalse(
            copy.requestedoffering_set.get(
                offering=self.other.offering
            ).single_request_per_proposal
        )

    def test_an_export_carries_it(self):
        document, _ = call_transfer.export_call(self.call)

        self.assertEqual(
            sorted(ro[FIELD] for ro in document["requested_offerings"]),
            sorted(self.call.requestedoffering_set.values_list(FIELD, flat=True)),
        )
        self.assertIn(True, [ro[FIELD] for ro in document["requested_offerings"]])


class AwardTest(AwardedResourcesBase):
    def setUp(self):
        super().setUp()
        self.other_requested_offering.single_request_per_proposal = True
        self.other_requested_offering.save(update_fields=[FIELD])
        self._start_allocation()
        utils.prefill_awarded_resources(self.proposal)
        self.client.force_authenticate(self.call_manager)
        self.url = factories.ProposalFactory.get_url(
            self.proposal, action="awarded_resources"
        )

    def _award(self):
        return self.client.post(
            self.url,
            {
                "requested_offering_uuid": self.other_requested_offering.uuid.hex,
                "limits": {"cpu": 5},
            },
            format="json",
        )

    def test_a_second_item_is_refused(self):
        self.assertEqual(self._award().status_code, 201)

        response = self._award()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("requested_offering_uuid", response.data)

    def test_an_item_is_not_moved_onto_a_second_one(self):
        self._award()
        item = self.proposal.awarded_resources.get(
            requested_offering=self.requested_offering
        )

        response = self.client.patch(
            f"{self.url}{item.uuid.hex}/",
            {"requested_offering_uuid": self.other_requested_offering.uuid.hex},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_items_repeated_before_the_limit_can_still_be_changed(self):
        items = [
            models.AwardedResource.objects.create(
                proposal=self.proposal,
                requested_offering=self.other_requested_offering,
                limits={"cpu": 5},
            )
            for _ in range(2)
        ]

        response = self.client.patch(
            f"{self.url}{items[0].uuid.hex}/",
            {
                "requested_offering_uuid": self.other_requested_offering.uuid.hex,
                "limits": {"cpu": 4},
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
