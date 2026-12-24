import uuid
from datetime import timedelta

from ddt import data, ddt
from django.urls import reverse
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.configuration.testing import override_config
from waldur_core.core.models import DESCRIPTION_LENGTH
from waldur_core.core.tests.helpers import EXPANDING_DESCRIPTION
from waldur_core.media.utils import dummy_image
from waldur_core.permissions import enums as permissions_enums
from waldur_core.permissions import utils as permissions_utils
from waldur_core.permissions.fixtures import CallRole, CustomerRole, GlobalRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.permissions.utils import grant_global_role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import enums as proposal_enums
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import CallStates, RequestedOfferingStates
from waldur_mastermind.proposal.tests import fixtures

from . import factories


@ddt
class PublicCallGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()

    @data(
        "staff",
        "owner",
        "user",
        "customer_support",
        "call_manager",
    )
    def test_active_call_should_be_visible_to_all_authenticated_users(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_public_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 1)

    def test_active_call_should_be_visible_to_unauthenticated_users(
        self,
    ):
        url = factories.CallFactory.get_public_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 1)


class PublicCallStateFilterTest(test.APITestCase):
    """The public list holds no draft, so it offers no draft to filter by:
    its managers see a draft on their own list."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.draft = factories.CallFactory(
            manager=self.fixture.call.manager, state=CallStates.DRAFT
        )
        self.url = factories.CallFactory.get_public_list_url()

    def test_a_draft_is_not_a_state_to_filter_by(self):
        response = self.client.get(self.url, {"state": CallStates.DRAFT})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_its_manager_does_not_find_it_there_either(self):
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(self.url)
        self.assertNotIn(self.draft.uuid.hex, [c["uuid"] for c in response.json()])
        response = self.client.get(
            self.url, {"state": [CallStates.ACTIVE, CallStates.ARCHIVED]}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)


class PublicCallOpenForOfferingFilterTest(test.APITestCase):
    """``open_for_offering_uuid`` must agree with the offering's open_for_proposals.

    ``offering_uuid`` stays deliberately loose: the offering page lists past and
    archived calls under it too.
    """

    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory()
        self.url = factories.CallFactory.get_public_list_url()

    def add_offering_to_call(self, with_round=True, **kwargs):
        kwargs.setdefault("call__state", CallStates.ACTIVE)
        requested_offering = factories.RequestedOfferingFactory(
            offering=self.offering, **kwargs
        )
        if with_round:
            factories.RoundFactory(call=requested_offering.call, opened=True)
        return requested_offering.call

    def get_calls(self, param):
        response = self.client.get(self.url, {param: self.offering.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [call["uuid"] for call in response.json()]

    def test_call_accepting_proposals_is_returned_by_both_filters(self):
        call = self.add_offering_to_call()

        self.assertEqual(self.get_calls("offering_uuid"), [call.uuid.hex])
        self.assertEqual(self.get_calls("open_for_offering_uuid"), [call.uuid.hex])

    def test_call_without_a_live_round_is_returned_by_offering_uuid_only(self):
        call = self.add_offering_to_call(with_round=False)

        self.assertEqual(self.get_calls("offering_uuid"), [call.uuid.hex])
        self.assertEqual(self.get_calls("open_for_offering_uuid"), [])

    def test_archived_call_is_returned_by_offering_uuid_only(self):
        call = self.add_offering_to_call(call__state=CallStates.ARCHIVED)

        self.assertEqual(self.get_calls("offering_uuid"), [call.uuid.hex])
        self.assertEqual(self.get_calls("open_for_offering_uuid"), [])

    def test_unaccepted_request_is_returned_by_offering_uuid_only(self):
        call = self.add_offering_to_call(state=RequestedOfferingStates.REQUESTED)

        self.assertEqual(self.get_calls("offering_uuid"), [call.uuid.hex])
        self.assertEqual(self.get_calls("open_for_offering_uuid"), [])

    def test_call_open_for_another_offering_is_not_returned(self):
        factories.RoundFactory(
            call=factories.RequestedOfferingFactory(call__state=CallStates.ACTIVE).call,
            opened=True,
        )

        self.assertEqual(self.get_calls("open_for_offering_uuid"), [])

    def test_call_whose_templates_skip_the_offering_is_not_returned(self):
        """Such a call strands the applicant on a proposal it cannot be added to."""
        call = self.add_offering_to_call()
        # A template on the same call, but for a different requested offering.
        factories.CallResourceTemplateFactory(call=call, requested_offering__call=call)

        self.assertEqual(self.get_calls("offering_uuid"), [call.uuid.hex])
        self.assertEqual(self.get_calls("open_for_offering_uuid"), [])

    def test_call_whose_template_covers_the_offering_is_returned(self):
        call = self.add_offering_to_call()
        factories.CallResourceTemplateFactory(
            call=call,
            requested_offering=models.RequestedOffering.objects.get(
                call=call, offering=self.offering
            ),
        )

        self.assertEqual(self.get_calls("open_for_offering_uuid"), [call.uuid.hex])


@ddt
class CallGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()

    def test_staff_can_get_all_calls(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 2)

    def test_call_manager_can_get_related_calls(self):
        user = self.fixture.call_manager
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # In the fixture, call_manager added only to self.call
        self.assertEqual(len(response.json()), 1)

    @data(
        "user",
        "customer_support",
    )
    def test_call_should_not_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 0)

    def test_call_is_visible_to_organization_owner(self):
        # CUSTOMER.OWNER carries CALL.LIST, so the owner sees their organization's calls.
        user = self.fixture.owner
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.json())


@ddt
class CallCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.manager = self.fixture.manager

    @data(
        "staff",
        "call_organizer_user",
    )
    def test_user_can_create_call(self, user):
        response = self.create_call(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(models.Call.objects.filter(uuid=response.data["uuid"]).exists())

    @data(
        "user",
        "owner",
        "customer_support",
    )
    def test_user_can_not_create_call(self, user):
        response = self.create_call(user)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(
        "call_manager",
    )
    def test_call_manager_can_not_create_call(self, user):
        response = self.create_call(user)
        # fails with 400 because call_manager has no access to call managing organization
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.manager.add_user(self.fixture.call_manager, CallRole.MANAGER)
        response = self.create_call(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def create_call(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_list_url()

        payload = {
            "name": "new call",
            "manager": factories.CallManagingOrganisationFactory.get_url(self.manager),
        }

        return self.client.post(url, payload)


@ddt
class CallUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.manager = self.fixture.manager

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_update_call(self, user):
        response = self.update_call(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.description, "new description")

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_update_call(self, user):
        response = self.update_call(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_sees_but_can_not_update_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.update_call("owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data(
        "reviewer_1",
        "panel_member",
    )
    def test_call_team_member_can_not_update_call(self, user):
        # A call role grants visibility, not authorship: reviewers and panel
        # members reach the call through the queryset but hold no UPDATE_CALL.
        response = self.update_call(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertNotEqual(self.call.description, "new description")

    def test_call_organizer_can_update_call(self):
        # The organizer's role is bound to the CallManagingOrganisation rather
        # than to the call, so the gate has to reach it through "manager".
        response = self.update_call(self.fixture.call_organizer_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.description, "new description")

    def update_call(self, user, payload=None, **kwargs):
        if not payload:
            payload = {"description": "new description"}

        if isinstance(user, str):
            user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(self.call)
        response = self.client.patch(url, payload, **kwargs)
        self.call.refresh_from_db()
        return response

    def _upload_call_document(self):
        url = factories.CallFactory.get_protected_url(
            self.call, action="attach_documents"
        )
        # attach_documents reads request.data.getlist("documents"), so the
        # files go in as a flat list. Wrapping each one in a dict cannot
        # survive multipart encoding -- Django stringifies the dict and the
        # repr lands in CallDocument.file instead of the upload.
        payload = {
            "documents": [
                dummy_image(),
                dummy_image(),
            ],
        }
        return self.client.post(url, payload, format="multipart")

    @data(
        "staff",
        "call_manager",
    )
    def test_upload_documents(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self._upload_call_document()
        call = models.Call.objects.get(uuid=self.call.uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        documents = call.calldocument_set.all()
        self.assertEqual(len(documents), 2)
        # Assert the upload actually landed in storage. A row count alone
        # passes even when the stored value is junk.
        for document in documents:
            self.assertTrue(
                document.file.name.startswith("call_documents/"),
                f"unexpected stored path: {document.file.name}",
            )
            self.assertTrue(document.file.storage.exists(document.file.name))
            self.assertGreater(document.file.size, 0)

    def test_attaching_a_string_instead_of_a_file_is_rejected(self):
        """The endpoint used to write request.data straight into a FileField.

        A caller could therefore store an arbitrary storage path rather than an
        upload, and the media rule would then hand out that file's URL.
        """
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CallFactory.get_protected_url(
            self.call, action="attach_documents"
        )

        response = self.client.post(
            url,
            {"documents": ["marketplace_order_attachments/someone-elses.pdf"]},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.CallDocument.objects.filter(call=self.call).exists())

    def test_detaching_an_unknown_document_returns_404(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CallFactory.get_protected_url(
            self.call, action="detach_documents"
        )

        response = self.client.post(
            url, {"documents": [uuid.uuid4().hex]}, format="multipart"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "staff",
        "call_manager",
    )
    def test_remove_documents(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(
            self.call, action="detach_documents"
        )
        self._upload_call_document()
        call_document_for_removal = models.CallDocument.objects.last()
        assert call_document_for_removal is not None
        payload = {
            "documents": [call_document_for_removal.uuid],
        }
        response = self.client.post(url, payload, format="multipart")
        call = models.Call.objects.get(uuid=self.call.uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(call.documents.all()), 1)


@ddt
class CallTeamManagementPermissionTest(test.APITestCase):
    """Managing the call team is gated on CALL.CREATE_PERMISSION /
    DELETE_PERMISSION (checked in UserRoleMutateSerializer against the call or
    its customer), not on UPDATE_CALL. The shipped CUSTOMER.OWNER role carries
    the former and not the latter, so the viewset's blanket UPDATE_CALL gate on
    unsafe methods must not reach these inherited actions."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        for perm in (
            permissions_enums.PermissionEnum.CREATE_CALL_PERMISSION,
            permissions_enums.PermissionEnum.DELETE_CALL_PERMISSION,
            permissions_enums.PermissionEnum.LIST_CALLS,
        ):
            CustomerRole.OWNER.add_permission(perm)

    def add_user(self, user, target):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.CallFactory.get_protected_url(self.call, action="add_user"),
            {"user": target.uuid.hex, "role": "CALL.REVIEWER"},
        )

    def test_owner_without_update_call_can_still_add_team_member(self):
        target = structure_factories.UserFactory()
        response = self.add_user(self.fixture.owner, target)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(self.call.has_user(target, CallRole.REVIEWER))

    def test_grant_on_call_records_reason(self):
        # The Peer Review Office grants access once the expert's contract is
        # signed and records that contract on the grant.
        target = structure_factories.UserFactory()
        reason = "Contract EHPC-2026-123 signed on 2026-12-01"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, action="add_user"),
            {"user": target.uuid.hex, "role": "CALL.REVIEWER", "reason": reason},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action="list_users"),
            {"user": target.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual([row["grant_reason"] for row in response.data], [reason])

    def test_reviewer_does_not_see_other_reviewers_reasons(self):
        # A reviewer's contract is between them and the office: the rest of
        # the call team, which may list it, does not read it.
        first = structure_factories.UserFactory()
        second = structure_factories.UserFactory()
        self.client.force_authenticate(self.fixture.owner)
        for user, reason in ((first, "Contract A-1"), (second, "Contract B-2")):
            response = self.client.post(
                factories.CallFactory.get_protected_url(self.call, action="add_user"),
                {"user": user.uuid.hex, "role": "CALL.REVIEWER", "reason": reason},
            )
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )

        self.client.force_authenticate(first)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action="list_users")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        reasons = {
            uuid.UUID(str(row["user_uuid"])).hex: row["grant_reason"]
            for row in response.data
        }
        self.assertEqual(reasons[first.uuid.hex], "Contract A-1")
        self.assertEqual(reasons[second.uuid.hex], "")

    @data("reviewer_1", "panel_member")
    def test_call_team_member_can_not_add_team_member(self, user):
        target = structure_factories.UserFactory()
        response = self.add_user(getattr(self.fixture, user), target)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.call.has_user(target, CallRole.REVIEWER))


class CallDescriptionLengthTest(test.APITestCase):
    """Oversized call descriptions must be rejected with 400, not blow up in the database."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.client.force_authenticate(self.fixture.staff)
        self.url = factories.CallFactory.get_protected_url(self.call)

    def test_description_over_limit_is_rejected(self):
        response = self.client.patch(
            self.url, {"description": "a" * (DESCRIPTION_LENGTH + 904)}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)

    def test_description_expanded_by_html_clean_is_rejected(self):
        self.assertLess(len(EXPANDING_DESCRIPTION), DESCRIPTION_LENGTH)

        response = self.client.patch(self.url, {"description": EXPANDING_DESCRIPTION})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("description", response.data)
        self.assertIn("sanitisation", str(response.data["description"]))

    def test_description_within_limit_is_accepted(self):
        response = self.client.patch(
            self.url, {"description": "a" * DESCRIPTION_LENGTH}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertEqual(len(self.call.description), DESCRIPTION_LENGTH)


@ddt
class CallDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.draft_call = self.fixture.new_call
        self.active_call = self.fixture.call
        self.draft_call.add_user(self.fixture.call_manager, CallRole.MANAGER)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_delete_call(self, user):
        response = self.delete_call(user, self.draft_call)
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, response.data
        )
        self.assertFalse(
            models.Call.objects.filter(uuid=self.draft_call.uuid.hex).exists()
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_not_delete_active_call(self, user):
        response = self.delete_call(user, self.active_call)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertTrue(
            models.Call.objects.filter(uuid=self.active_call.uuid.hex).exists()
        )

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_delete_call(self, user):
        response = self.delete_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_sees_but_can_not_delete_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.delete_call("owner", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.Call.objects.filter(uuid=self.draft_call.uuid.hex).exists()
        )

    @data("REVIEWER", "PANEL_MEMBER")
    def test_call_team_member_can_not_delete_call(self, role):
        self.draft_call.add_user(self.fixture.user, getattr(CallRole, role))
        response = self.delete_call("user", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.Call.objects.filter(uuid=self.draft_call.uuid.hex).exists()
        )

    def delete_call(self, user, call):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(call)
        response = self.client.delete(url)
        return response


@ddt
class CallActivateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.draft_call = self.fixture.new_call
        self.active_call = self.fixture.call
        self.draft_call.add_user(self.fixture.call_manager, CallRole.MANAGER)
        # A call must have at least one offering to be activated.
        factories.RequestedOfferingFactory(call=self.draft_call)

    def test_user_can_not_activate_call_without_offering(self):
        factories.RoundFactory(call=self.draft_call)
        self.draft_call.requestedoffering_set.all().delete()
        response = self.activate_call("staff", self.draft_call)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_activate_call_with_round_and_reviewer(self, user):
        factories.RoundFactory(call=self.draft_call)
        self.draft_call.add_user(self.fixture.user, CallRole.REVIEWER)
        response = self.activate_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.draft_call.state, CallStates.ACTIVE)

    def test_user_can_not_activate_call_whose_offering_has_no_plan(self):
        """Such a call activates fine and then cannot be applied to.

        The applicant's resource-request form lists only offerings carrying a
        plan, so the picker would be empty with no indication why. A plan can
        only be set while the offering is still requested, so activation is the
        last point it is still fixable.
        """
        factories.RoundFactory(call=self.draft_call)
        self.draft_call.requestedoffering_set.update(plan=None)

        response = self.activate_call("staff", self.draft_call)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.draft_call.refresh_from_db()
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    def test_a_planless_offering_that_was_never_accepted_does_not_block(self):
        factories.RoundFactory(call=self.draft_call)
        factories.RequestedOfferingFactory(
            call=self.draft_call,
            state=RequestedOfferingStates.REQUESTED,
            plan=None,
        )

        response = self.activate_call("staff", self.draft_call)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @data("staff")
    def test_user_can_not_activate_call_without_round(self, user):
        response = self.activate_call(user, self.draft_call)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    @data("staff")
    def test_user_can_activate_call_without_reviewer(self, user):
        factories.RoundFactory(
            call=self.draft_call,
        )
        response = self.activate_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.draft_call.state, CallStates.ACTIVE)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_not_activate_active_call(self, user):
        response = self.activate_call(user, self.active_call)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertEqual(self.active_call.state, CallStates.ACTIVE)

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_activate_call(self, user):
        response = self.activate_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.data)

    def test_owner_sees_but_can_not_activate_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.activate_call("owner", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        self.assertEqual(self.active_call.state, CallStates.ACTIVE)

    @data("REVIEWER", "PANEL_MEMBER")
    def test_call_team_member_can_not_activate_call(self, role):
        factories.RoundFactory(call=self.draft_call)
        self.draft_call.add_user(self.fixture.user, getattr(CallRole, role))
        response = self.activate_call("user", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    def activate_call(self, user, call):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(call, "activate")
        response = self.client.post(url)
        call.refresh_from_db()
        return response


@ddt
class CallArchiveTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.draft_call = self.fixture.new_call
        self.draft_call.add_user(self.fixture.call_manager, CallRole.MANAGER)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_archive_call(self, user):
        response = self.archive_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.draft_call.state, CallStates.ARCHIVED)

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_archive_call(self, user):
        response = self.archive_call(user, self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.data)

    def test_owner_sees_but_can_not_archive_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.archive_call("owner", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    @data("REVIEWER", "PANEL_MEMBER")
    def test_call_team_member_can_not_archive_call(self, role):
        self.draft_call.add_user(self.fixture.user, getattr(CallRole, role))
        response = self.archive_call("user", self.draft_call)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.draft_call.state, CallStates.DRAFT)

    def archive_call(self, user, call):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(call, "archive")
        response = self.client.post(url)
        call.refresh_from_db()
        return response


@ddt
class CallDuplicateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.source = self.fixture.call
        self.source.add_user(self.fixture.call_manager, CallRole.MANAGER)
        # Seed config that should follow the duplicate.
        factories.RoundFactory(call=self.source)
        factories.RequestedOfferingFactory(call=self.source)

    @data("staff", "call_organizer_user")
    def test_user_can_duplicate_call(self, user):
        response = self.duplicate_call(user, self.source, name="Copy of call")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_uuid = response.data["uuid"]
        self.assertNotEqual(new_uuid, self.source.uuid.hex)
        new_call = models.Call.objects.get(uuid=new_uuid)
        self.assertEqual(new_call.name, "Copy of call")
        self.assertEqual(new_call.state, CallStates.DRAFT)
        # Config travels with the duplicate.
        self.assertEqual(new_call.round_set.count(), self.source.round_set.count())
        self.assertEqual(
            new_call.requestedoffering_set.count(),
            self.source.requestedoffering_set.count(),
        )
        # New offerings start in REQUESTED state regardless of source state.
        self.assertTrue(
            all(
                ro.state == RequestedOfferingStates.REQUESTED
                for ro in new_call.requestedoffering_set.all()
            )
        )
        # Source unchanged.
        self.source.refresh_from_db()
        self.assertEqual(self.source.state, CallStates.ACTIVE)

    def test_call_manager_can_not_duplicate_call(self):
        # CallRole.MANAGER can update an existing call but lacks CREATE_CALL,
        # which is required to spawn a new one.
        response = self.duplicate_call("call_manager", self.source, name="Copy of call")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)

    @data("user", "customer_support")
    def test_user_can_not_duplicate_call(self, user):
        response = self.duplicate_call(user, self.source, name="Copy of call")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, response.data)

    def test_owner_sees_but_can_not_duplicate_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.duplicate_call("owner", self.source, name="Copy of call")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)

    def test_duplicate_requires_name(self):
        response = self.duplicate_call("staff", self.source, name="")
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_duplicate_does_not_copy_proposals(self):
        # Attach a proposal to the source's first round so we can prove it
        # does not appear in the duplicate.
        source_round = self.source.round_set.first()
        factories.ProposalFactory(round=source_round)
        response = self.duplicate_call("staff", self.source, name="Copy")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        proposal_count = sum(r.proposal_set.count() for r in new_call.round_set.all())
        self.assertEqual(proposal_count, 0)

    def test_duplicate_keeps_the_project_templates(self):
        self.source.project_name_template = "{proposal_name}"
        self.source.project_description_template = "{proposal_summary}"
        self.source.save()

        response = self.duplicate_call("staff", self.source, name="Copy")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new_call.project_name_template, "{proposal_name}")
        self.assertEqual(new_call.project_description_template, "{proposal_summary}")

    def test_duplicate_can_skip_sections(self):
        # Skip rounds and offerings on the duplicate; expect zero of each.
        response = self.duplicate_call(
            "staff",
            self.source,
            name="Skinny copy",
            copy_rounds=False,
            copy_offerings=False,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new_call.round_set.count(), 0)
        self.assertEqual(new_call.requestedoffering_set.count(), 0)

    def test_duplicate_skips_resource_templates_when_offerings_excluded(self):
        # Resource templates depend on RequestedOffering; skipping offerings
        # must also drop the templates to avoid orphan FKs.
        ro = self.source.requestedoffering_set.first()
        factories.CallResourceTemplateFactory(call=self.source, requested_offering=ro)
        response = self.duplicate_call(
            "staff",
            self.source,
            name="No-offerings copy",
            copy_offerings=False,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new_call.resource_templates.count(), 0)

    def _forms(self):
        """A step form used by two steps, a second step form, and the
        application form, each with a question."""
        review_form = checklist_factories.ChecklistFactory(
            name="Review", checklist_type=ChecklistTypes.WORKFLOW_STEP
        )
        checklist_factories.QuestionFactory(checklist=review_form)
        panel_form = checklist_factories.ChecklistFactory(
            name="Panel report", checklist_type=ChecklistTypes.WORKFLOW_STEP
        )
        checklist_factories.QuestionFactory(checklist=panel_form)
        application_form = checklist_factories.ChecklistFactory(
            name="Export control",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
        )
        checklist_factories.QuestionFactory(checklist=application_form)
        for key, form in (
            ("technical_assessment", review_form),
            ("expert_review", review_form),
            ("panel_review", panel_form),
        ):
            factories.CallWorkflowStepFactory(call=self.source, key=key, checklist=form)
        self.source.compliance_checklist = application_form
        self.source.save()
        return review_form, panel_form, application_form

    def _step_forms(self, call):
        return {
            step.key: step.checklist
            for step in call.workflow_steps.filter(checklist__isnull=False)
        }

    def test_duplicate_shares_the_forms_by_default(self):
        review_form, panel_form, application_form = self._forms()
        checklist_count = checklist_models.Checklist.objects.count()

        response = self.duplicate_call("staff", self.source, name="Copy")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(new_call.compliance_checklist, application_form)
        self.assertEqual(
            self._step_forms(new_call),
            {
                "technical_assessment": review_form,
                "expert_review": review_form,
                "panel_review": panel_form,
            },
        )
        self.assertEqual(checklist_models.Checklist.objects.count(), checklist_count)

    def test_duplicate_can_copy_the_forms(self):
        review_form, panel_form, application_form = self._forms()
        answer = checklist_factories.AnswerFactory(question=review_form.questions.get())

        response = self.duplicate_call(
            "staff", self.source, name="Copy", copy_forms=True
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        forms = self._step_forms(new_call)
        # A form two steps use is copied once, and both use the copy.
        self.assertEqual(forms["technical_assessment"], forms["expert_review"])
        self.assertNotEqual(forms["technical_assessment"], review_form)
        self.assertNotEqual(forms["panel_review"], panel_form)
        self.assertNotEqual(new_call.compliance_checklist, application_form)
        self.assertEqual(forms["technical_assessment"].name, "Review (Copy)")
        self.assertEqual(forms["panel_review"].name, "Panel report (Copy)")
        self.assertEqual(new_call.compliance_checklist.name, "Export control (Copy)")
        for form in (*forms.values(), new_call.compliance_checklist):
            self.assertEqual(form.organization, self.fixture.customer)
            self.assertEqual(form.questions.count(), 1)
        # The source call keeps its forms, and no answers are copied.
        self.assertEqual(
            self._step_forms(self.source)["technical_assessment"], review_form
        )
        self.source.refresh_from_db()
        self.assertEqual(self.source.compliance_checklist, application_form)
        self.assertEqual(
            list(checklist_models.Answer.objects.values_list("pk", flat=True)),
            [answer.pk],
        )

    def test_copied_forms_are_named_after_the_new_call(self):
        review_form, _panel_form, _application_form = self._forms()
        # Named as the copy an import or an earlier duplicate made for the
        # source call.
        review_form.name = f"Review ({self.source.name})"
        review_form.save()
        checklist_factories.ChecklistFactory(
            name="Review (Copy)", checklist_type=ChecklistTypes.WORKFLOW_STEP
        )

        response = self.duplicate_call(
            "staff", self.source, name="Copy", copy_forms=True
        )

        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertEqual(
            self._step_forms(new_call)["expert_review"].name, "Review (Copy, 2)"
        )

    def test_without_the_steps_only_the_application_form_is_copied(self):
        _review_form, _panel_form, application_form = self._forms()
        checklist_count = checklist_models.Checklist.objects.count()

        response = self.duplicate_call(
            "staff",
            self.source,
            name="Copy",
            copy_forms=True,
            copy_workflow_steps=False,
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        new_call = models.Call.objects.get(uuid=response.data["uuid"])
        self.assertNotEqual(new_call.compliance_checklist, application_form)
        self.assertEqual(
            checklist_models.Checklist.objects.count(), checklist_count + 1
        )

    def duplicate_call(self, user, call, *, name, **section_flags):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        url = factories.CallFactory.get_protected_url(call, "duplicate")
        return self.client.post(url, {"name": name, **section_flags})


@ddt
class RequestedOfferingsGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.url = factories.RequestedOfferingFactory.get_list_url(self.fixture.call)

    @data(
        "staff",
        "call_manager",
    )
    def test_call_should_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(len(response.json()))

    @data(
        "user",
        "customer_support",
    )
    def test_call_should_not_be_visible(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_call_is_visible_to_organization_owner(self):
        # CUSTOMER.OWNER carries CALL.LIST, so the owner sees their organization's calls.
        user = self.fixture.owner
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_state_filter_applied(self):
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.ACCEPTED,
        )
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.CANCELED,
        )

        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(
            self.url, {"state": RequestedOfferingStates.REQUESTED}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]["state"], RequestedOfferingStates.REQUESTED)

    def test_state_filter_multiple_states(self):
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.ACCEPTED,
        )
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.CANCELED,
        )

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url,
            {
                "state": [
                    RequestedOfferingStates.REQUESTED,
                    RequestedOfferingStates.ACCEPTED,
                ]
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return 3: 1 REQUESTED from fixture, 1 ACCEPTED from fixture, 1 ACCEPTED created here
        self.assertEqual(len(response.json()), 3)
        states = {item["state"] for item in response.json()}
        self.assertEqual(
            states,
            {RequestedOfferingStates.REQUESTED, RequestedOfferingStates.ACCEPTED},
        )

    def test_state_filter_no_results(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url, {"state": RequestedOfferingStates.CANCELED}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 0)

    def test_without_state_filter_returns_all(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return 2 from fixtures
        self.assertEqual(len(response.json()), 2)

    def test_state_filter_ignores_invalid_values(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url, {"state": "invalid_state"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return all offerings from fixture: 2
        self.assertEqual(len(response.json()), 2)

    def test_state_filter_mixed_valid_and_invalid(self):
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.ACCEPTED,
        )
        factories.RequestedOfferingFactory(
            call=self.fixture.call,
            state=RequestedOfferingStates.CANCELED,
        )

        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(
            self.url,
            {
                "state": [
                    RequestedOfferingStates.REQUESTED,
                    "invalid_state",
                    RequestedOfferingStates.ACCEPTED,
                ]
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return only REQUESTED and ACCEPTED (ignoring "invalid_state")
        self.assertEqual(len(response.json()), 3)
        states = {item["state"] for item in response.json()}
        self.assertEqual(
            states,
            {RequestedOfferingStates.REQUESTED, RequestedOfferingStates.ACCEPTED},
        )


@ddt
class RequestedOfferingsCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.url = factories.RequestedOfferingFactory.get_list_url(self.fixture.call)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_add_offering_to_call(self, user):
        response = self.add_offering(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.RequestedOffering.objects.filter(uuid=response.data["uuid"]).exists()
        )

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_add_offering_to_call(self, user):
        response = self.add_offering(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_sees_but_can_not_add_offering_to_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.add_offering("owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_validate_attributes(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.fixture.offering
            ),
            "attributes": None,
        }
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_attributes_are_not_required(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.fixture.offering
            )
        }
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def add_offering(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.fixture.offering
            ),
            "attributes": '{"cores": 100}',
        }

        return self.client.post(self.url, payload)


@ddt
class RequestedOfferingsUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.requested_offering = self.fixture.requested_offering
        self.url = factories.RequestedOfferingFactory.get_url(
            self.fixture.call, self.requested_offering
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_update_requested_offering(self, user):
        response = self.update_requested_offering(user)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_not_update_accepted_offering(self, user):
        self.requested_offering.state = RequestedOfferingStates.ACCEPTED
        self.requested_offering.save()
        response = self.update_requested_offering(user)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_add_offering_to_call(self, user):
        response = self.update_requested_offering(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_sees_but_can_not_add_offering_to_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.update_requested_offering("owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def update_requested_offering(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        payload = {
            "attributes": '{"cores": 300}',
        }
        response = self.client.patch(self.url, payload)
        self.requested_offering.refresh_from_db()
        return response


@ddt
class RequestedOfferingsDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.requested_offering = self.fixture.requested_offering
        self.url = factories.RequestedOfferingFactory.get_url(
            self.fixture.call, self.requested_offering
        )

    @data(
        "staff",
        "call_manager",
    )
    def test_user_can_update_requested_offering(self, user):
        response = self.delete_requested_offering(user)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    @data(
        "user",
        "customer_support",
    )
    def test_user_can_not_add_offering_to_call(self, user):
        response = self.delete_requested_offering(user)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_owner_sees_but_can_not_add_offering_to_call(self):
        # The owner sees the call through CALL.LIST but holds no call write permission.
        response = self.delete_requested_offering("owner")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_delete_requested_offering_with_connected_proposals(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        url = factories.RequestedOfferingFactory.get_url(
            self.fixture.call, self.fixture.requested_offering_accepted
        )
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def delete_requested_offering(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        return self.client.delete(self.url)

    def test_call_organizer_user_can_get_call_via_proposal_endpoint(self):
        self.client.force_authenticate(self.fixture.call_organizer_user)
        url = factories.CallFactory.get_protected_url(self.fixture.call)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], self.fixture.call.uuid.hex)


@ddt
class AvailableChecklistsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.url = factories.CallFactory.get_protected_list_url(
            action="available_compliance_checklists"
        )

    def test_staff_can_get_available_checklists(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.checklist.uuid.hex)

    def test_call_organizer_can_get_available_checklists(self):
        self.client.force_authenticate(self.fixture.call_organizer_user)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_user_without_permission_cannot_get_checklists(self):
        self.client.force_authenticate(self.fixture.user)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_call_manager_can_get_available_checklists(self):
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.checklist.uuid.hex)

    def test_call_manager_of_another_organization_cannot_get_checklists(self):
        other = fixtures.ProposalFixture()
        self.client.force_authenticate(other.call_manager)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @override_config(PAT_ENABLED=True)
    def test_token_needs_create_call_scope(self):
        for scope, expected in (
            (permissions_enums.PermissionEnum.LIST_CALLS, status.HTTP_403_FORBIDDEN),
            (permissions_enums.PermissionEnum.CREATE_CALL, status.HTTP_200_OK),
        ):
            with self.subTest(scope=scope):
                use_pat(self.client, self.fixture.call_organizer_user, scope.value)
                response = self.client.get(
                    self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
                )
                self.assertEqual(response.status_code, expected)

    def test_customer_uuid_is_required(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("customer_uuid", response.data)

    def test_nonexistent_customer_returns_error(self):
        self.client.force_authenticate(self.fixture.staff)
        fake_uuid = uuid.uuid4().hex
        response = self.client.get(self.url, {"customer_uuid": fake_uuid})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Customer not found", str(response.data))

    @data("staff", "call_manager")
    def test_malformed_customer_uuid_returns_error(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(self.url, {"customer_uuid": "not-a-uuid"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Customer not found", str(response.data))

    @data("staff", "call_manager")
    def test_customer_without_call_managing_org_returns_error(self, user):
        customer = structure_factories.CustomerFactory()
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(self.url, {"customer_uuid": customer.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "Customer does not have a call managing organization", str(response.data)
        )

    def test_checklist_type_filtering(self):
        checklist_factories.ChecklistFactory(checklist_type="random")
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url,
            {
                "customer_uuid": self.fixture.customer.uuid.hex,
                "checklist_type": ChecklistTypes.PROPOSAL_COMPLIANCE,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], self.checklist.uuid.hex)

    def test_response_includes_required_fields(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        checklist_data = response.data[0]
        self.assertIn("uuid", checklist_data)
        self.assertIn("name", checklist_data)
        self.assertIn("description", checklist_data)
        self.assertIn("checklist_type", checklist_data)
        self.assertIn("questions_count", checklist_data)
        self.assertIn("category_name", checklist_data)
        self.assertIn("category_uuid", checklist_data)


@ddt
class CallProposalSlugTemplateSerializerTest(test.APITestCase):
    """Tests for proposal_slug_template field validation in Call serializer."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        # Create a fresh active call without proposals
        self.call = factories.CallFactory(
            manager=self.fixture.manager,
            state=CallStates.ACTIVE,
            created_by=self.fixture.owner,
        )
        # Add call_manager to the new call
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)
        self.url = factories.CallFactory.get_protected_url(self.call)

    def test_valid_template_accepted(self):
        """Valid template passes validation."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": "{call_slug}-{year}-{counter_padded}"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.call.refresh_from_db()
        self.assertEqual(
            self.call.proposal_slug_template,
            "{call_slug}-{year}-{counter_padded}",
        )

    def test_valid_template_with_all_variables(self):
        """Template with all allowed variables passes validation."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url,
            {
                "proposal_slug_template": "{org_slug}-{call_slug}-{round_slug}-{year}{month}-{counter}-{counter_padded}"
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_empty_template_accepted(self):
        """Empty template is accepted (uses default)."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(self.url, {"proposal_slug_template": ""})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_null_template_accepted(self):
        """Null template is accepted (uses default)."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(self.url, {"proposal_slug_template": None})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_invalid_placeholder_rejected(self):
        """Invalid placeholder raises validation error."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": "{invalid}-{counter_padded}"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Invalid placeholders", str(response.data))
        self.assertIn("invalid", str(response.data))

    def test_multiple_invalid_placeholders_rejected(self):
        """Multiple invalid placeholders are listed in error."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": "{foo}-{bar}-{counter_padded}"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("bar", str(response.data))
        self.assertIn("foo", str(response.data))

    def test_malformed_template_rejected(self):
        """Malformed template raises validation error."""
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url,
            {"proposal_slug_template": "{call_slug"},  # Missing closing brace
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_change_template_with_proposals(self):
        """Cannot change template when proposals exist."""
        # Create a proposal to lock the template
        round_obj = factories.RoundFactory(call=self.call)
        factories.ProposalFactory(round=round_obj)

        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": "{call_slug}-{counter_padded}"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("proposals exist", str(response.data))

    def test_can_set_same_template_with_proposals(self):
        """Can set the same template value when proposals exist."""
        # Set initial template
        self.call.proposal_slug_template = "{call_slug}-{counter_padded}"
        self.call.save()

        # Create a proposal
        round_obj = factories.RoundFactory(call=self.call)
        factories.ProposalFactory(round=round_obj)

        # Setting the same value should be allowed
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": "{call_slug}-{counter_padded}"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("", None)
    def test_cannot_clear_template_with_proposals(self, value):
        self.call.proposal_slug_template = "{call_slug}-{counter_padded}"
        self.call.save()
        factories.ProposalFactory(round=factories.RoundFactory(call=self.call))

        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": value}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("proposals exist", str(response.data))
        self.call.refresh_from_db()
        self.assertEqual(
            self.call.proposal_slug_template, "{call_slug}-{counter_padded}"
        )

    @data("", None)
    def test_can_resend_empty_template_with_proposals(self, value):
        # No template and an empty one both mean "use the default".
        factories.ProposalFactory(round=factories.RoundFactory(call=self.call))

        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            self.url, {"proposal_slug_template": value}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_template_field_in_response(self):
        """Template field is included in API response."""
        self.call.proposal_slug_template = "{org_slug}-{counter_padded}"
        self.call.save()

        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("proposal_slug_template", response.data)
        self.assertEqual(
            response.data["proposal_slug_template"], "{org_slug}-{counter_padded}"
        )


class CallPanelChairTest(test.APITestCase):
    """``Call.panel_chair`` is one flagged panel member, cleared on revocation."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.manager = self.fixture.call_manager
        self.chair = self.fixture.panel_member
        self.url = factories.CallFactory.get_protected_url(self.call)

    def _set_chair(self, user, value):
        self.client.force_authenticate(user)
        return self.client.patch(self.url, {"panel_chair": value})

    def test_manager_sets_panel_member_as_chair(self):
        response = self._set_chair(self.manager, self.chair.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["panel_chair_uuid"], self.chair.uuid.hex)
        self.assertEqual(response.data["panel_chair_name"], self.chair.full_name)
        self.call.refresh_from_db()
        self.assertEqual(self.call.panel_chair, self.chair)

    def test_chair_must_be_panel_member(self):
        response = self._set_chair(self.manager, self.fixture.reviewer_1.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("panel_chair", response.data)

    def test_chair_can_be_unset(self):
        self.call.panel_chair = self.chair
        self.call.save()
        response = self._set_chair(self.manager, None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertIsNone(self.call.panel_chair)

    def test_panel_member_cannot_set_chair(self):
        response = self._set_chair(self.chair, self.chair.uuid.hex)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_revoking_panel_role_clears_chair(self):
        self.call.panel_chair = self.chair
        self.call.save()
        # The Team tab's remove action, admin revocation and the expiry sweep
        # all funnel through UserRole.revoke(), which delete_user wraps.
        permissions_utils.delete_user(
            self.call, self.chair, CallRole.PANEL_MEMBER, self.manager
        )
        self.call.refresh_from_db()
        self.assertIsNone(self.call.panel_chair)

    def test_expired_panel_role_clears_chair(self):
        from waldur_core.permissions import tasks as permission_tasks

        self.call.panel_chair = self.chair
        self.call.save()
        UserRole.objects.filter(
            user=self.chair, role__name=CallRole.PANEL_MEMBER.name
        ).update(expiration_time=timezone.now() - timedelta(days=1))
        permission_tasks.check_expired_permissions()
        self.call.refresh_from_db()
        self.assertIsNone(self.call.panel_chair)

    def test_chair_cannot_be_set_on_create(self):
        self.client.force_authenticate(self.fixture.call_organizer_user)
        response = self.client.post(
            factories.CallFactory.get_protected_list_url(),
            {
                "name": "Chaired call",
                "manager": factories.CallManagingOrganisationFactory.get_url(
                    self.fixture.manager
                ),
                "panel_chair": self.chair.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("panel_chair", response.data)

    def test_public_call_does_not_expose_chair(self):
        self.call.panel_chair = self.chair
        self.call.save()
        self.client.force_authenticate(self.fixture.reviewer_1)
        response = self.client.get(factories.CallFactory.get_public_url(self.call))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("panel_chair", response.data)


class CallOrderAuthorTest(test.APITestCase):
    """Configuring whose name the orders a call places carry (#449)."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.url = factories.CallFactory.get_protected_url(self.call)
        self.client.force_authenticate(self.fixture.staff)

    def patch(self, payload):
        response = self.client.patch(self.url, payload)
        self.call.refresh_from_db()
        return response

    def eligible_user(self, **kwargs):
        """Someone the call may name as the author of its orders -- here, one
        of its own managers. The choice is restricted to people already
        attached to the call, so a bare UserFactory is not selectable."""
        user = structure_factories.UserFactory(**kwargs)
        self.call.add_user(user, CallRole.MANAGER)
        return user

    def test_default_is_the_applicant(self):
        self.assertEqual(
            self.call.order_author,
            proposal_enums.OrderAuthors.APPLICANT,
        )

    def test_a_role_can_be_chosen(self):
        response = self.patch({"order_author": "project_manager"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.order_author, "project_manager")

    def test_specific_user_can_be_selected_before_the_contact_is_named(self):
        # The settings page edits one field per request, so the mode has to be
        # selectable on its own. Until the contact is named the resolver falls
        # back to the project's roles.
        response = self.patch({"order_author": "specific_user"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.order_author, "specific_user")
        self.assertIsNone(self.call.order_author_user)

    def test_named_contact_must_be_reachable(self):
        unreachable = self.eligible_user(email="")

        response = self.patch(
            {
                "order_author": "specific_user",
                "order_author_user": unreachable.uuid.hex,
            }
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("order_author_user", response.data)

    def test_named_contact_is_accepted(self):
        grants_office = self.eligible_user()

        response = self.patch(
            {
                "order_author": "specific_user",
                "order_author_user": grants_office.uuid.hex,
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.order_author_user, grants_office)

    def test_contact_can_be_set_on_a_call_already_using_specific_user(self):
        # The two halves are writable independently, so validation has to read
        # the stored choice when only the contact is sent.
        grants_office = self.eligible_user()
        self.call.order_author = proposal_enums.OrderAuthors.SPECIFIC_USER
        self.call.order_author_user = self.eligible_user()
        self.call.save()

        response = self.patch({"order_author_user": grants_office.uuid.hex})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.order_author_user, grants_office)

    def test_contact_fields_are_null_not_absent_when_unset(self):
        # A dotted source over a nullable FK drops the key from the payload
        # unless allow_null is set, while the generated SDK still types it as
        # required. Most calls have no named contact, so that is the norm.
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for field in (
            "order_author_user",
            "order_author_user_uuid",
            "order_author_user_name",
        ):
            self.assertIn(field, response.data)
            self.assertIsNone(response.data[field])

    def test_inactive_contact_is_refused(self):
        # The candidate queryset is built from User.objects, the active-only
        # manager, so this never reaches the email check below.
        inactive = self.eligible_user(is_active=False)

        response = self.patch(
            {
                "order_author": "specific_user",
                "order_author_user": inactive.uuid.hex,
            }
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("order_author_user", response.data)

    def test_switching_to_specific_user_rechecks_the_stored_contact(self):
        # The panel edits one field per request, so the mode can be flipped
        # long after the contact was named. If that contact has since lost its
        # address -- an SSO sync clearing it, say -- the switch must not go
        # through just because this payload does not mention them.
        stale = self.eligible_user()
        self.call.order_author_user = stale
        self.call.save()
        stale.email = ""
        stale.save(update_fields=["email"])

        response = self.patch({"order_author": "specific_user"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("order_author_user", response.data)

    def test_an_unreachable_stored_contact_does_not_block_other_edits(self):
        # The check is on the two fields, not on the call: everything else
        # stays editable while that state is being sorted out.
        stale = self.eligible_user()
        self.call.order_author = proposal_enums.OrderAuthors.SPECIFIC_USER
        self.call.order_author_user = stale
        self.call.save()
        stale.email = ""
        stale.save(update_fields=["email"])

        response = self.patch({"reviews_visible_to_submitters": True})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_contact_can_be_cleared(self):
        self.call.order_author = proposal_enums.OrderAuthors.SPECIFIC_USER
        self.call.order_author_user = self.eligible_user()
        self.call.save()

        response = self.patch({"order_author_user": None})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self.call.order_author_user)

    def test_an_unrelated_user_cannot_be_named(self):
        # Whoever is named starts receiving the call's ticket mail and gets a
        # helpdesk account created for them, so anyone with UPDATE_CALL must not
        # be able to point that at an arbitrary account in the deployment.
        stranger = structure_factories.UserFactory()

        response = self.patch(
            {
                "order_author": "specific_user",
                "order_author_user": stranger.uuid.hex,
            }
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("order_author_user", response.data)
        self.assertIsNone(self.call.order_author_user)

    def test_an_unrelated_user_is_refused_like_a_missing_one(self):
        # The same message either way: the field must not report whether a uuid
        # belongs to a real account.
        stranger = structure_factories.UserFactory()
        missing = uuid.uuid4().hex

        unrelated = self.patch({"order_author_user": stranger.uuid.hex})
        nonexistent = self.patch({"order_author_user": missing})

        self.assertEqual(unrelated.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(nonexistent.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            str(unrelated.data["order_author_user"][0]),
            str(nonexistent.data["order_author_user"][0]),
        )

    def test_a_member_of_the_managing_organisation_can_be_named(self):
        # A grants office sitting on the call's organisation rather than on the
        # call itself is still a legitimate contact.
        grants_office = structure_factories.UserFactory()
        self.fixture.customer.add_user(grants_office, CustomerRole.OWNER)

        response = self.patch(
            {
                "order_author": "specific_user",
                "order_author_user": grants_office.uuid.hex,
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.call.order_author_user, grants_office)


class GlobalScopeCallTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.client.force_authenticate(self.user)

    def grant(self, role_name, *permissions):
        role = GlobalRole.get(role_name)
        for permission in permissions:
            role.add_permission(permission)
        grant_global_role(self.user, role)

    def uuids(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {item["uuid"] for item in response.data}

    def test_list_and_update_calls(self):
        first = factories.CallFactory()
        second = factories.CallFactory()
        self.grant(
            "GLOBAL.CALL_EDITOR",
            permissions_enums.PermissionEnum.LIST_CALLS,
            permissions_enums.PermissionEnum.UPDATE_CALL,
        )
        self.assertEqual(
            self.uuids(factories.CallFactory.get_protected_list_url()),
            {first.uuid.hex, second.uuid.hex},
        )
        response = self.client.patch(
            factories.CallFactory.get_protected_url(first),
            {"name": "Renamed call"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        first.refresh_from_db()
        self.assertEqual(first.name, "Renamed call")

    def test_list_rounds(self):
        first = factories.RoundFactory()
        second = factories.RoundFactory()
        self.grant("GLOBAL.ROUND_READER", permissions_enums.PermissionEnum.LIST_ROUNDS)
        self.assertEqual(
            self.uuids(reverse("call-round-list")),
            {first.uuid.hex, second.uuid.hex},
        )

    def test_list_calls_opens_reviews(self):
        review = factories.ReviewFactory()
        self.grant("GLOBAL.CALL_READER", permissions_enums.PermissionEnum.LIST_CALLS)
        self.assertEqual(
            self.uuids(factories.ReviewFactory.get_list_url()),
            {review.uuid.hex},
        )

    def test_list_rounds_does_not_open_coi_disclosures(self):
        disclosure = factories.COIDisclosureFormFactory()
        self.grant(
            "GLOBAL.ROUND_READER_ONLY",
            permissions_enums.PermissionEnum.LIST_ROUNDS,
        )
        self.assertNotIn(
            disclosure.uuid.hex,
            self.uuids(reverse("coi-disclosure-list")),
        )

    def test_list_calls_does_not_open_coi_disclosures(self):
        disclosure = factories.COIDisclosureFormFactory()
        self.grant(
            "GLOBAL.CALL_DISCLOSURE_READER",
            permissions_enums.PermissionEnum.LIST_CALLS,
        )
        self.assertNotIn(
            disclosure.uuid.hex,
            self.uuids(reverse("coi-disclosure-list")),
        )

    def test_list_calls_does_not_open_reviewer_bids(self):
        proposal = factories.ProposalFactory()
        bid = models.ReviewerBid.objects.create(
            call=proposal.round.call,
            reviewer=factories.ReviewerProfileFactory(),
            proposal=proposal,
            bid="eager",
        )
        self.grant(
            "GLOBAL.CALL_BID_READER",
            permissions_enums.PermissionEnum.LIST_CALLS,
        )
        self.assertNotIn(bid.uuid.hex, self.uuids(reverse("reviewer-bid-list")))

    def test_list_proposals(self):
        first = factories.ProposalFactory()
        second = factories.ProposalFactory()
        self.grant(
            "GLOBAL.PROPOSAL_READER", permissions_enums.PermissionEnum.LIST_PROPOSALS
        )
        self.assertEqual(
            self.uuids(factories.ProposalFactory.get_list_url()),
            {first.uuid.hex, second.uuid.hex},
        )
