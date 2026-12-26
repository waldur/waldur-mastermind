"""Changing the offering of a resource request moves the request."""

from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import models, views
from waldur_mastermind.proposal.enums import (
    CallStates,
    ProposalStates,
    RequestedOfferingStates,
)
from waldur_mastermind.proposal.tests import factories, fixtures

FIELD = "requested_offering_uuid"


class MoveRequestTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.state = CallStates.ACTIVE
        self.call.save(update_fields=["state"])
        self.proposal = self.fixture.proposal
        self.proposal.requestedresource_set.all().delete()
        self.old = self.offering("cores")
        self.new = self.offering("gpus")
        self.request = factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.old,
            limits={"cores": 5},
            attributes={},
        )
        self.client.force_authenticate(self.fixture.proposal_creator)

    def offering(self, component, **kwargs):
        kwargs.setdefault("call", self.call)
        kwargs.setdefault("state", RequestedOfferingStates.ACCEPTED)
        requested = factories.RequestedOfferingFactory(**kwargs)
        requested.offering.components.all().delete()
        marketplace_factories.OfferingComponentFactory(
            offering=requested.offering,
            type=component,
            billing_type="limit",
        )
        return requested

    def patch(self, **payload):
        return self.client.patch(
            factories.RequestedResourceFactory.get_url(self.proposal, self.request),
            payload,
            format="json",
        )

    def move(self, requested_offering, **payload):
        return self.patch(**{FIELD: requested_offering.uuid.hex}, **payload)

    def assertStays(self, response, field=FIELD):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn(field, response.data)
        self.request.refresh_from_db()
        self.assertEqual(self.request.requested_offering, self.old)
        self.assertEqual(self.request.limits, {"cores": 5})

    def test_the_request_is_moved(self):
        response = self.move(self.new, limits={"gpus": 2}, attributes={})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            str(response.data["requested_offering"]["uuid"]).replace("-", ""),
            self.new.uuid.hex,
        )
        self.request.refresh_from_db()
        self.assertEqual(self.request.requested_offering, self.new)
        self.assertEqual(self.request.limits, {"gpus": 2})

    def test_sending_its_own_offering_changes_nothing(self):
        # Also where a new request would be refused.
        self.old.state = RequestedOfferingStates.CANCELED
        self.old.save(update_fields=["state"])

        response = self.move(self.old, limits={"cores": 5})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.request.refresh_from_db()
        self.assertEqual(self.request.requested_offering, self.old)

    def test_an_offering_of_another_call_is_refused(self):
        other = self.offering("gpus", call=factories.CallFactory())

        self.assertStays(self.move(other, limits={}))

    def test_an_offering_not_accepted_is_refused(self):
        requested = self.offering("gpus", state=RequestedOfferingStates.REQUESTED)

        self.assertStays(self.move(requested, limits={}))

    def test_an_offering_of_another_round_is_refused(self):
        self.new.rounds.add(factories.RoundFactory(call=self.call))

        self.assertStays(self.move(self.new, limits={}))

    def test_amounts_of_the_old_offering_are_refused(self):
        self.assertStays(self.move(self.new, limits={"cores": 1}), "limits")

    def test_stored_amounts_have_to_suit_the_new_offering(self):
        self.assertStays(self.move(self.new), "limits")

    def test_a_call_with_templates_does_not_accept_it(self):
        factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.new
        )

        self.assertStays(self.move(self.new, limits={}))

    def test_a_request_made_from_a_template_is_not_moved(self):
        self.use_template()

        self.assertStays(self.move(self.new, limits={"cores": 5}))

    def test_the_template_is_not_changed(self):
        template = self.use_template()
        other = factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.new, name="Other"
        )

        same = self.patch(call_resource_template_uuid=template.uuid.hex)
        self.assertEqual(same.status_code, status.HTTP_200_OK, same.data)
        self.assertStays(
            self.patch(call_resource_template_uuid=other.uuid.hex),
            "call_resource_template_uuid",
        )

    def use_template(self):
        template = factories.CallResourceTemplateFactory(
            call=self.call, requested_offering=self.old, limits={"cores": 5}
        )
        self.request.call_resource_template = template
        self.request.save(update_fields=["call_resource_template"])
        return template

    def test_offerings_being_assessed_are_fixed(self):
        factories.CallWorkflowStepFactory(call=self.call, step="technical_assessment")
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal, step="technical_assessment"
        )
        models.StepContribution.objects.create(
            proposal_step=instance, requested_offering=self.old
        )

        self.assertStays(self.move(self.new, limits={"gpus": 2}))

    def test_a_submitted_proposal_is_not_changed(self):
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save(update_fields=["state"])

        response = self.move(self.new, limits={"gpus": 2})

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.request.refresh_from_db()
        self.assertEqual(self.request.requested_offering, self.old)

    def completions(self):
        return checklist_models.ChecklistCompletion.objects.filter(
            scope_content_type=ContentType.objects.get_for_model(
                models.RequestedResource
            ),
            scope_object_id=self.request.pk,
        )

    def give_answers(self, *offerings):
        checklist = checklist_factories.ChecklistFactory()
        for offering in offerings:
            offering.request_checklist = checklist
            offering.save(update_fields=["request_checklist"])
        self.request.refresh_from_db()
        self.request.ensure_request_completion()

    def give_purchase_order(self):
        self.request.purchase_order_reference = "PO-1"
        self.request.attachment.save("po.pdf", ContentFile(b"po"))
        storage, name = self.request.attachment.storage, self.request.attachment.name
        assert name
        self.addCleanup(storage.delete, name)
        return storage, name

    def test_answers_to_the_old_offerings_questions_go(self):
        self.give_answers(self.old)

        response = self.move(self.new, limits={"gpus": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.completions().exists())

    def test_answers_go_when_both_offerings_ask_the_same_questions(self):
        self.give_answers(self.old, self.new)
        before = self.completions().get()

        response = self.move(self.new, limits={"gpus": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.completions().filter(pk=before.pk).exists())

    def test_the_purchase_order_goes(self):
        storage, name = self.give_purchase_order()

        with self.captureOnCommitCallbacks(execute=True):
            response = self.move(self.new, limits={"gpus": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["attachment"])
        self.request.refresh_from_db()
        self.assertFalse(self.request.has_purchase_order)
        self.assertFalse(storage.exists(name))

    def test_a_purchase_order_reference_sent_along_is_kept(self):
        self.give_purchase_order()

        self.move(self.new, limits={"gpus": 2}, purchase_order_reference="PO-2")

        self.request.refresh_from_db()
        self.assertEqual(self.request.purchase_order_reference, "PO-2")
        self.assertFalse(self.request.attachment)

    def test_a_refused_move_keeps_the_purchase_order(self):
        storage, name = self.give_purchase_order()

        with self.captureOnCommitCallbacks(execute=True):
            self.assertStays(self.move(self.new, limits={"cores": 1}), "limits")

        self.assertEqual(self.request.purchase_order_reference, "PO-1")
        self.assertTrue(storage.exists(name))

    def test_options_of_the_old_offering_go(self):
        self.request.attributes = {"partition": "gpu"}
        self.request.save(update_fields=["attributes"])

        response = self.move(self.new, limits={"gpus": 2})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.request.refresh_from_db()
        self.assertEqual(self.request.attributes, {})

    def test_the_request_is_read_under_the_lock(self):
        self.client.force_authenticate(self.fixture.staff)
        steps = []
        lock = models.Proposal.objects.select_for_update
        read = views.ProposalViewSet._requested_resources_read

        def record_lock(*args, **kwargs):
            steps.append("lock")
            return lock(*args, **kwargs)

        def record_read(*args, **kwargs):
            steps.append("read")
            return read(*args, **kwargs)

        with (
            mock.patch.object(
                models.Proposal.objects, "select_for_update", record_lock
            ),
            mock.patch.object(
                views.ProposalViewSet,
                "_requested_resources_read",
                staticmethod(record_read),
            ),
        ):
            response = self.patch(description="New")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(steps[:2], ["lock", "read"])

    def test_moving_the_template_drops_what_belonged_to_the_offering(self):
        template = self.use_template()
        self.give_answers(self.old)
        self.give_purchase_order()
        url = factories.CallResourceTemplateFactory.get_url(self.call, template)
        self.client.force_authenticate(self.fixture.staff)

        same = self.client.patch(url, {"name": "Renamed"}, format="json")
        self.assertEqual(same.status_code, status.HTTP_200_OK, same.data)
        self.request.refresh_from_db()
        self.assertTrue(self.request.attachment)

        moved = self.client.patch(
            url,
            {
                "name": "Renamed",
                "requested_offering": factories.RequestedOfferingFactory.get_url(
                    self.call, self.new
                ),
                "limits": {"gpus": 2},
                "attributes": {},
            },
            format="json",
        )

        self.assertEqual(moved.status_code, status.HTTP_200_OK, moved.data)
        self.request.refresh_from_db()
        self.assertEqual(self.request.requested_offering, self.new)
        self.assertFalse(self.request.has_purchase_order)
        self.assertFalse(self.completions().exists())
