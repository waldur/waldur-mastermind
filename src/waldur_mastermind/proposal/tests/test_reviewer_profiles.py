"""Tests for reviewer profile functionality."""

from datetime import timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import utils as checklist_utils
from waldur_core.checklist.enums import AutofillSources
from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, CustomerRole, ProjectRole
from waldur_core.permissions.models import Role
from waldur_core.permissions.tests.factories import RoleFactory
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import (
    ExpertiseProficiencyLevels,
    ReviewerAffiliationTypes,
    ReviewerPoolInvitationStatuses,
)
from waldur_mastermind.proposal.tests import factories


class ReviewerProfileModelTest(TestCase):
    """Test ReviewerProfile model."""

    def test_create_reviewer_profile(self):
        """Can create a reviewer profile linked to a user."""
        user = structure_factories.UserFactory()
        profile = models.ReviewerProfile.objects.create(
            user=user,
            orcid_id="0000-0001-2345-6789",
            biography="Test biography",
        )

        self.assertEqual(profile.user, user)
        self.assertEqual(profile.orcid_id, "0000-0001-2345-6789")
        self.assertIsNotNone(profile.uuid)

    def test_one_profile_per_user(self):
        """Each user can only have one reviewer profile."""
        user = structure_factories.UserFactory()
        models.ReviewerProfile.objects.create(user=user)

        with self.assertRaises(Exception):
            models.ReviewerProfile.objects.create(user=user)

    def test_alternative_names_stored_as_list(self):
        """Alternative names are stored as a JSON list."""
        profile = factories.ReviewerProfileFactory(
            alternative_names=["John Smith", "J. Smith", "John A. Smith"]
        )

        profile.refresh_from_db()
        self.assertEqual(len(profile.alternative_names), 3)
        self.assertIn("John Smith", profile.alternative_names)


class ReviewerAffiliationModelTest(TestCase):
    """Test ReviewerAffiliation model."""

    def test_create_affiliation(self):
        """Can create an affiliation linked to a profile."""
        profile = factories.ReviewerProfileFactory()
        org = structure_factories.CustomerFactory()

        affiliation = models.ReviewerAffiliation.objects.create(
            reviewer_profile=profile,
            organization=org,
            organization_name=org.name,
            position_title="Professor",
            start_date="2020-01-01",
            affiliation_type=ReviewerAffiliationTypes.EMPLOYMENT,
        )

        self.assertEqual(affiliation.reviewer_profile, profile)
        self.assertEqual(affiliation.organization, org)

    def test_current_affiliation_has_no_end_date(self):
        """Current affiliations have null end_date."""
        affiliation = factories.ReviewerAffiliationFactory(end_date=None)
        self.assertIsNone(affiliation.end_date)

    def test_affiliation_types(self):
        """All affiliation types can be used."""
        profile = factories.ReviewerProfileFactory()

        for aff_type in ReviewerAffiliationTypes.values:
            affiliation = factories.ReviewerAffiliationFactory(
                reviewer_profile=profile,
                affiliation_type=aff_type,
            )
            self.assertEqual(affiliation.affiliation_type, aff_type)


class ReviewerExpertiseModelTest(TestCase):
    """Test ReviewerExpertise model."""

    def test_create_expertise(self):
        """Can create expertise entries."""
        profile = factories.ReviewerProfileFactory()

        expertise = models.ReviewerExpertise.objects.create(
            reviewer_profile=profile,
            expertise_keyword="machine learning",
            proficiency_level=ExpertiseProficiencyLevels.EXPERT,
            years_experience=10,
        )

        self.assertEqual(expertise.expertise_keyword, "machine learning")
        self.assertEqual(expertise.proficiency_level, ExpertiseProficiencyLevels.EXPERT)

    def test_proficiency_levels(self):
        """All proficiency levels can be used."""
        profile = factories.ReviewerProfileFactory()

        for level in ExpertiseProficiencyLevels.values:
            expertise = factories.ReviewerExpertiseFactory(
                reviewer_profile=profile,
                proficiency_level=level,
            )
            self.assertEqual(expertise.proficiency_level, level)

    def test_expertise_with_category(self):
        """Expertise can be linked to a category."""
        category = factories.ExpertiseCategoryFactory()
        expertise = factories.ReviewerExpertiseFactory(expertise_category=category)

        self.assertEqual(expertise.expertise_category, category)


class ReviewerPublicationModelTest(TestCase):
    """Test ReviewerPublication model."""

    def test_create_publication(self):
        """Can create publication entries."""
        profile = factories.ReviewerProfileFactory()

        publication = models.ReviewerPublication.objects.create(
            reviewer_profile=profile,
            title="A Novel Approach to Machine Learning",
            doi="10.1234/test.123456",
            publication_year=2023,
            venue="Journal of AI Research",
            venue_type="journal",
        )

        self.assertEqual(publication.title, "A Novel Approach to Machine Learning")
        self.assertEqual(publication.doi, "10.1234/test.123456")

    def test_coauthors_stored_as_json(self):
        """Coauthors are stored as JSON list."""
        publication = factories.ReviewerPublicationFactory(
            coauthors=[
                {"name": "Alice Smith", "orcid": "0000-0001-1111-1111"},
                {"name": "Bob Jones", "orcid": None},
            ]
        )

        publication.refresh_from_db()
        self.assertEqual(len(publication.coauthors), 2)
        self.assertEqual(publication.coauthors[0]["name"], "Alice Smith")


class ExpertiseCategoryModelTest(TestCase):
    """Test hierarchical ExpertiseCategory model."""

    def test_create_root_category(self):
        """Can create a root category."""
        category = models.ExpertiseCategory.objects.create(
            name="Computer Science",
            code="CS",
            level=0,
        )

        self.assertIsNone(category.parent)
        self.assertEqual(category.level, 0)

    def test_create_child_category(self):
        """Can create child categories."""
        parent = factories.ExpertiseCategoryFactory(level=0)
        child = models.ExpertiseCategory.objects.create(
            name="Machine Learning",
            code="CS-ML",
            parent=parent,
            level=1,
        )

        self.assertEqual(child.parent, parent)
        self.assertEqual(child.level, 1)


class CallReviewerPoolModelTest(TestCase):
    """Test CallReviewerPool model."""

    def test_create_pool_member(self):
        """Can add a reviewer to a call's pool."""
        call = factories.CallFactory()
        reviewer = factories.ReviewerProfileFactory()

        pool_member = models.CallReviewerPool.objects.create(
            call=call,
            reviewer=reviewer,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
            max_assignments=5,
        )

        self.assertEqual(pool_member.call, call)
        self.assertEqual(pool_member.reviewer, reviewer)
        self.assertIsNotNone(pool_member.invitation_token)

    def test_invitation_token_generated(self):
        """Invitation token is auto-generated."""
        pool_member = factories.CallReviewerPoolFactory()
        self.assertIsNotNone(pool_member.invitation_token)
        self.assertGreater(len(pool_member.invitation_token), 20)

    def test_invitation_statuses(self):
        """All invitation statuses can be used."""
        for status_val in ReviewerPoolInvitationStatuses.values:
            pool_member = factories.CallReviewerPoolFactory(
                invitation_status=status_val,
            )
            self.assertEqual(pool_member.invitation_status, status_val)


class ReviewerProfileAPITest(test.APITestCase):
    """Test reviewer profile API endpoints."""

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.staff = structure_factories.UserFactory(is_staff=True)

    def test_create_own_profile(self):
        """User can create their own profile."""
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url(action="me")
        response = self.client.post(
            url,
            {
                "orcid_id": "0000-0001-2345-6789",
                "biography": "I am a researcher.",
            },
        )

        self.assertIn(
            response.status_code, [status.HTTP_200_OK, status.HTTP_201_CREATED]
        )
        self.assertTrue(models.ReviewerProfile.objects.filter(user=self.user).exists())

    def test_create_own_profile_through_the_list(self):
        """Posting to the list creates the caller's own profile, as /me/ does."""
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url()
        response = self.client.post(url, {"biography": "I am a researcher."})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        profile = models.ReviewerProfile.objects.get(user=self.user)
        self.assertEqual(profile.biography, "I am a researcher.")
        self.assertEqual(response.data["uuid"], profile.uuid.hex)

    def test_create_through_the_list_ignores_another_user(self):
        """The profile is always the caller's, whoever the body names."""
        other = structure_factories.UserFactory()
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url()
        response = self.client.post(
            url,
            {
                "user": structure_factories.UserFactory.get_url(other),
                "biography": "Not theirs.",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(models.ReviewerProfile.objects.filter(user=self.user).exists())
        self.assertFalse(models.ReviewerProfile.objects.filter(user=other).exists())

    def test_create_through_the_list_twice_is_refused(self):
        """A second profile for the same user is refused, not a server error."""
        factories.ReviewerProfileFactory(user=self.user)
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url()
        response = self.client.post(url, {"biography": "Again."})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            models.ReviewerProfile.objects.filter(user=self.user).count(), 1
        )

    def test_profiles_without_an_orcid_do_not_collide(self):
        """A blank ORCID is stored as none, so many profiles can lack one."""
        other = structure_factories.UserFactory()
        url = factories.ReviewerProfileFactory.get_list_url()
        for user in (self.user, other):
            self.client.force_authenticate(user)
            response = self.client.post(url, {"orcid_id": "", "biography": "x"})
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        self.assertEqual(
            models.ReviewerProfile.objects.filter(
                user__in=[self.user, other], orcid_id__isnull=True
            ).count(),
            2,
        )

    def test_disconnecting_two_orcids_leaves_both_profiles_without_one(self):
        """Disconnecting stored "" before, so the second disconnect failed."""
        first = factories.ReviewerProfileFactory(
            user=self.user, orcid_id="0000-0001-2345-6789"
        )
        second = factories.ReviewerProfileFactory(orcid_id="0000-0002-3456-7890")
        for profile in (first, second):
            self.client.force_authenticate(profile.user)
            url = factories.ReviewerProfileFactory.get_url(
                profile, action="disconnect-orcid"
            )
            response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.orcid_id)
        self.assertIsNone(second.orcid_id)

    def test_another_integrity_error_is_not_reported_as_a_duplicate_profile(self):
        """Only a profile created in between is reported as already existing."""
        self.client.force_authenticate(self.user)
        url = factories.ReviewerProfileFactory.get_list_url()
        with mock.patch(
            "waldur_mastermind.proposal.serializers."
            "ReviewerProfileCreateSerializer.create",
            side_effect=IntegrityError("another clash"),
        ):
            with self.assertRaises(IntegrityError):
                self.client.post(url, {"biography": "x"})

    @override_config(REVIEWER_PROFILES_ENABLED=False)
    def test_create_through_the_list_is_refused_when_profiles_are_off(self):
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url()
        response = self.client.post(url, {"biography": "Off."})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.ReviewerProfile.objects.filter(user=self.user).exists())

    def test_get_own_profile(self):
        """User can retrieve their own profile."""
        profile = factories.ReviewerProfileFactory(user=self.user)
        self.client.force_authenticate(self.user)

        url = factories.ReviewerProfileFactory.get_list_url(action="me")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["uuid"], profile.uuid.hex)

    def test_staff_can_list_profiles(self):
        """Staff can list all reviewer profiles."""
        factories.ReviewerProfileFactory()
        factories.ReviewerProfileFactory()

        self.client.force_authenticate(self.staff)

        url = factories.ReviewerProfileFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data), 2)

    def test_staff_can_search_and_order_profiles_by_user_name(self):
        jurgen = factories.ReviewerProfileFactory(
            user=structure_factories.UserFactory(
                first_name="Jürgen", last_name="Müller"
            )
        )
        anna = factories.ReviewerProfileFactory(
            user=structure_factories.UserFactory(first_name="Anna", last_name="Berg")
        )
        self.client.force_authenticate(self.staff)
        url = factories.ReviewerProfileFactory.get_list_url()

        # The full name, without its accents: only the normalised name matches.
        response = self.client.get(url, {"user_name": "jurgen muller"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([p["uuid"] for p in response.data], [jurgen.uuid.hex])

        response = self.client.get(url, {"o": "user_name"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        uuids = [p["uuid"] for p in response.data]
        self.assertLess(uuids.index(anna.uuid.hex), uuids.index(jurgen.uuid.hex))


class ReviewerPoolAPITest(test.APITestCase):
    """Test reviewer pool API endpoints."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.call = factories.CallFactory()
        self.call.add_user(self.staff, CallRole.MANAGER)

    def test_pool_member_exists(self):
        """Pool members can be created via factory."""
        pool_member = factories.CallReviewerPoolFactory(call=self.call)
        self.assertEqual(pool_member.call, self.call)
        self.assertIsNotNone(pool_member.reviewer)


class ReviewerInvitationAPITest(test.APITestCase):
    """Test reviewer invitation token-based endpoints."""

    def test_accept_invitation_with_valid_token(self):
        """Reviewer can accept invitation with valid token."""
        pool_member = factories.CallReviewerPoolFactory(
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        token = pool_member.invitation_token

        self.client.force_authenticate(present(pool_member.reviewer).user)
        url = f"http://testserver/api/reviewer-invitations/{token}/accept/"
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        pool_member.refresh_from_db()
        self.assertEqual(
            pool_member.invitation_status,
            ReviewerPoolInvitationStatuses.ACCEPTED,
        )

    def test_decline_invitation_with_valid_token(self):
        """Reviewer can decline invitation with valid token."""
        pool_member = factories.CallReviewerPoolFactory(
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        token = pool_member.invitation_token

        self.client.force_authenticate(present(pool_member.reviewer).user)
        url = f"http://testserver/api/reviewer-invitations/{token}/decline/"
        response = self.client.post(url, {"reason": "Too busy"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        pool_member.refresh_from_db()
        self.assertEqual(
            pool_member.invitation_status,
            ReviewerPoolInvitationStatuses.DECLINED,
        )

    def test_invalid_token_returns_404(self):
        """Invalid token returns 404."""
        url = "http://testserver/api/reviewer-invitations/invalid-token/accept/"
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class COIDisclosureModelTest(TestCase):
    """Test COI disclosure form model."""

    def test_create_disclosure(self):
        """Can create a COI disclosure form via factory."""
        disclosure = factories.COIDisclosureFormFactory()

        self.assertIsNotNone(disclosure.uuid)
        self.assertIsNotNone(disclosure.reviewer)

    def test_disclosure_factory(self):
        """COI disclosure can be created via factory."""
        disclosure = factories.COIDisclosureFormFactory()

        self.assertIsNotNone(disclosure.uuid)
        self.assertIsNotNone(disclosure.reviewer)

    def test_disclosure_with_call(self):
        """Disclosure can be linked to a call."""
        call = factories.CallFactory()
        disclosure = factories.COIDisclosureFormFactory(call=call)

        self.assertEqual(disclosure.call, call)


class ConflictOfInterestAPITest(test.APITestCase):
    """Test COI management API endpoints."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.call = factories.CallFactory()
        self.call.add_user(self.staff, CallRole.MANAGER)
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(round=self.round)
        self.reviewer = factories.ReviewerProfileFactory()

    def test_manager_can_view_conflicts(self):
        """Call manager can view conflicts for their call."""
        factories.ConflictOfInterestFactory(
            reviewer=self.reviewer,
            proposal=self.proposal,
            call=self.call,
        )

        self.client.force_authenticate(self.staff)

        url = factories.CallFactory.get_protected_url(self.call, action="conflicts")
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_manager_can_filter_conflicts_by_reviewer_name(self):
        """Conflicts can be filtered by the reviewer's name."""
        alice = structure_factories.UserFactory(
            first_name="Alice", last_name="Reviewer"
        )
        conflict = factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=alice),
            proposal=self.proposal,
            call=self.call,
        )
        factories.ConflictOfInterestFactory(
            reviewer=self.reviewer,
            proposal=self.proposal,
            call=self.call,
        )

        self.client.force_authenticate(self.staff)

        response = self.client.get(
            "http://testserver/api/conflicts-of-interest/",
            {"reviewer_name": "alice"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], conflict.uuid.hex)

    def test_manager_can_dismiss_conflict(self):
        """Call manager can dismiss a conflict."""
        conflict = factories.ConflictOfInterestFactory(
            reviewer=self.reviewer,
            proposal=self.proposal,
            call=self.call,
        )

        self.client.force_authenticate(self.staff)

        url = (
            f"http://testserver/api/conflicts-of-interest/{conflict.uuid.hex}/dismiss/"
        )
        response = self.client.post(
            url, {"status": "dismissed", "review_notes": "Not a real conflict"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        conflict.refresh_from_db()
        self.assertEqual(conflict.status, "dismissed")

    def test_manager_can_waive_conflict(self):
        """Call manager can waive a conflict with management plan."""
        conflict = factories.ConflictOfInterestFactory(
            reviewer=self.reviewer,
            proposal=self.proposal,
            call=self.call,
        )

        self.client.force_authenticate(self.staff)

        url = f"http://testserver/api/conflicts-of-interest/{conflict.uuid.hex}/waive/"
        response = self.client.post(
            url,
            {
                "status": "waived",
                "review_notes": "Minor conflict",
                "management_plan": "Reviewer will be supervised during review",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        conflict.refresh_from_db()
        self.assertEqual(conflict.status, "waived")
        self.assertIsNotNone(conflict.management_plan)


class ReviewerProfileVisibilityTest(test.APITestCase):
    """Who may read the profiles of a call's reviewer pool: exactly those who
    may manage that pool."""

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.organisation = factories.CallManagingOrganisationFactory(
            customer=self.customer
        )
        self.call = factories.CallFactory(manager=self.organisation)

        self.organizer_role = Role.objects.get_system_role(
            "CUSTOMER.CALL_ORGANIZER",
            content_type=ContentType.objects.get_for_model(
                models.CallManagingOrganisation
            ),
        )
        for role in (CallRole.MANAGER, self.organizer_role):
            role.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
            role.add_permission(PermissionEnum.LIST_CALLS)
        # Mirrors permissions.yaml: owners and readers see their
        # organisation's calls but do not manage their review.
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_CALLS)
        CustomerRole.READER.add_permission(PermissionEnum.LIST_CALLS)

        self.pooled = present(
            factories.CallReviewerPoolFactory(call=self.call).reviewer
        )
        self.pending = factories.CallReviewerPoolFactory(
            call=self.call,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        ).reviewer
        self.other_call_pooled = factories.CallReviewerPoolFactory().reviewer
        self.unpooled = factories.ReviewerProfileFactory()

    def visible(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ReviewerProfileFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def manages_pool(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "reviewer-pool")
        )
        return response.status_code == status.HTTP_200_OK

    def assert_sees_pool(self, user):
        self.assertTrue(self.manages_pool(user))
        self.assertEqual(self.visible(user), {self.pooled.uuid.hex})

    def assert_sees_nothing(self, user):
        self.assertFalse(self.manages_pool(user))
        self.assertEqual(self.visible(user), set())

    def test_call_manager_sees_accepted_pool_members(self):
        user = structure_factories.UserFactory()
        self.call.add_user(user, CallRole.MANAGER)
        self.assert_sees_pool(user)

    def test_call_organiser_of_the_managing_organisation_sees_them(self):
        user = structure_factories.UserFactory()
        self.organisation.add_user(user, self.organizer_role)
        self.assert_sees_pool(user)

    def test_owner_who_organises_the_calls_sees_them(self):
        user = structure_factories.UserFactory()
        self.customer.add_user(user, CustomerRole.OWNER)
        self.organisation.add_user(user, self.organizer_role)
        self.assert_sees_pool(user)

    def test_owner_without_the_organiser_role_does_not(self):
        # Ownership alone does not let the user manage the pool either.
        user = structure_factories.UserFactory()
        self.customer.add_user(user, CustomerRole.OWNER)
        self.assert_sees_nothing(user)

    def test_call_organiser_of_another_organisation_does_not(self):
        user = structure_factories.UserFactory()
        factories.CallManagingOrganisationFactory().add_user(user, self.organizer_role)
        self.assert_sees_nothing(user)

    def test_organisation_reader_does_not(self):
        user = structure_factories.UserFactory()
        self.customer.add_user(user, CustomerRole.READER)
        self.assert_sees_nothing(user)

    def test_results_reader_does_not(self):
        results_reader = RoleFactory(
            content_type=ContentType.objects.get_for_model(models.Call)
        )
        results_reader.add_permission(PermissionEnum.VIEW_CALL_RESULTS)
        results_reader.add_permission(PermissionEnum.LIST_CALLS)
        user = structure_factories.UserFactory()
        self.call.add_user(user, results_reader)
        self.assert_sees_nothing(user)

    def test_project_member_does_not(self):
        project = structure_factories.ProjectFactory(customer=self.customer)
        user = structure_factories.UserFactory()
        project.add_user(user, ProjectRole.ADMIN)
        self.assert_sees_nothing(user)

    def test_another_reviewer_sees_only_their_own_profile(self):
        user = structure_factories.UserFactory()
        self.call.add_user(user, CallRole.REVIEWER)
        own = factories.CallReviewerPoolFactory(
            call=self.call, reviewer=factories.ReviewerProfileFactory(user=user)
        ).reviewer
        assert own is not None
        self.assertFalse(self.manages_pool(user))
        self.assertEqual(self.visible(user), {own.uuid.hex})

    def test_profile_of_a_manager_role_on_another_call_stays_hidden(self):
        user = structure_factories.UserFactory()
        other_call = factories.CallFactory(manager=self.organisation)
        other_call.add_user(user, CallRole.MANAGER)
        self.assertEqual(self.visible(user), set())

    def test_list_does_not_query_per_profile(self):
        user = structure_factories.UserFactory()
        self.organisation.add_user(user, self.organizer_role)
        self.client.force_authenticate(user)
        url = factories.ReviewerProfileFactory.get_list_url()
        category = factories.ExpertiseCategoryFactory()

        def add_pooled_profile():
            profile = factories.CallReviewerPoolFactory(call=self.call).reviewer
            assert profile is not None
            factories.ReviewerAffiliationFactory(reviewer_profile=profile)
            factories.ReviewerExpertiseFactory(
                reviewer_profile=profile, expertise_category=category
            )
            factories.ReviewerPublicationFactory(reviewer_profile=profile)
            models.ReviewerPublicationRequest.objects.create(
                profile=profile, created_by=profile.user
            )

        add_pooled_profile()
        with CaptureQueriesContext(connection) as two:
            self.client.get(url)
        for _ in range(3):
            add_pooled_profile()
        with CaptureQueriesContext(connection) as five:
            response = self.client.get(url)

        self.assertEqual(len(response.data), 5)
        self.assertEqual(len(five), len(two))
        filled = [p for p in response.data if p["affiliations"]]
        self.assertEqual(len(filled), 4)
        for item in filled:
            self.assertEqual(len(item["expertise_set"]), 1)
            self.assertEqual(len(item["publications"]), 1)
            self.assertIsNotNone(item["publication_request"])


class OrcidAutofillTest(TestCase):
    """A form question may suggest the ORCID of the user's reviewer profile."""

    def test_orcid_comes_from_the_reviewer_profile(self):
        user = structure_factories.UserFactory()
        factories.ReviewerProfileFactory(user=user, orcid_id="0000-0002-1825-0097")
        self.assertEqual(
            checklist_utils.autofill_value(AutofillSources.ORCID, user),
            "0000-0002-1825-0097",
        )

    def test_user_without_a_reviewer_profile_has_none(self):
        user = structure_factories.UserFactory()
        self.assertEqual(
            checklist_utils.autofill_value(AutofillSources.ORCID, user), ""
        )


@override_config(
    ORCID_CLIENT_ID="client",
    ORCID_CLIENT_SECRET="secret",
    ORCID_REDIRECT_URI="https://portal.example.com/orcid-callback/",
)
class OrcidConnectTest(test.APITestCase):
    """Connecting ORCID binds the authorization code to whoever started it."""

    def setUp(self):
        self.profile = factories.ReviewerProfileFactory(orcid_id=None)
        self.user = self.profile.user
        self.connect_url = factories.ReviewerProfileFactory.get_url(
            self.profile, action="connect-orcid"
        )
        self.callback_url = self.connect_url + "callback/"
        self.token = {
            "orcid": "0000-0002-1825-0097",
            "access_token": "access",
            "refresh_token": "refresh",
        }

    def start(self, user=None):
        self.client.force_authenticate(user or self.user)
        response = self.client.get(self.connect_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        query = parse_qs(urlparse(response.data["authorization_url"]).query)
        self.assertEqual(
            query["redirect_uri"], ["https://portal.example.com/orcid-callback/"]
        )
        return query["state"][0]

    def finish(self, state, user=None):
        self.client.force_authenticate(user or self.user)
        with mock.patch(
            "waldur_mastermind.proposal.orcid_service.exchange_code_for_token",
            return_value=self.token,
        ) as exchange:
            response = self.client.post(
                self.callback_url, {"code": "code", "state": state}
            )
        return response, exchange

    def test_owner_connects_with_the_state_they_were_given(self):
        response, exchange = self.finish(self.start())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        exchange.assert_called_once_with("code")
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.orcid_id, "0000-0002-1825-0097")

    def test_callback_without_state_is_refused(self):
        self.client.force_authenticate(self.user)
        with mock.patch(
            "waldur_mastermind.proposal.orcid_service.exchange_code_for_token"
        ) as exchange:
            response = self.client.post(self.callback_url, {"code": "code"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        exchange.assert_not_called()

    def test_tampered_state_is_refused(self):
        response, exchange = self.finish(self.start() + "x")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        exchange.assert_not_called()

    def test_state_of_another_user_is_refused(self):
        """An attacker's own state cannot be replayed into a victim's callback."""
        attacker_profile = factories.ReviewerProfileFactory(orcid_id=None)
        attacker_state = factories.ReviewerProfileFactory.get_url(
            attacker_profile, action="connect-orcid"
        )
        self.client.force_authenticate(attacker_profile.user)
        attacker_state = parse_qs(
            urlparse(self.client.get(attacker_state).data["authorization_url"]).query
        )["state"][0]

        response, exchange = self.finish(attacker_state)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        exchange.assert_not_called()
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.orcid_id)

    def test_expired_state_is_refused(self):
        state = self.start()
        with mock.patch(
            "waldur_mastermind.proposal.orcid_service.ORCID_STATE_MAX_AGE",
            timedelta(seconds=-1),
        ):
            response, exchange = self.finish(state)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        exchange.assert_not_called()

    def test_staff_cannot_connect_someone_elses_profile(self):
        staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(staff)

        self.assertEqual(
            self.client.get(self.connect_url).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        response, exchange = self.finish("anything", user=staff)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        exchange.assert_not_called()

    def test_orcid_linked_to_another_profile_is_refused(self):
        factories.ReviewerProfileFactory(orcid_id=self.token["orcid"])

        response, _ = self.finish(self.start())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.profile.refresh_from_db()
        self.assertIsNone(self.profile.orcid_id)

    def test_edits_made_during_the_exchange_are_kept(self):
        state = self.start()

        def exchange(code):
            models.ReviewerProfile.objects.filter(pk=self.profile.pk).update(
                biography="Edited meanwhile."
            )
            return self.token

        self.client.force_authenticate(self.user)
        with mock.patch(
            "waldur_mastermind.proposal.orcid_service.exchange_code_for_token",
            side_effect=exchange,
        ):
            response = self.client.post(
                self.callback_url, {"code": "code", "state": state}
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.profile.refresh_from_db()
        self.assertEqual(self.profile.biography, "Edited meanwhile.")
        self.assertEqual(self.profile.orcid_id, self.token["orcid"])

    def test_orcid_unconfigured_between_the_steps_is_a_bad_request(self):
        state = self.start()
        self.client.force_authenticate(self.user)
        with override_config(ORCID_CLIENT_ID=""):
            response = self.client.post(
                self.callback_url, {"code": "code", "state": state}
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
