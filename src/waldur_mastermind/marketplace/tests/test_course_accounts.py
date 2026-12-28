import datetime
import uuid
from unittest.mock import patch

import httpx
import respx
from ddt import data, ddt
from django.core.exceptions import ValidationError
from rest_framework import status, test

from waldur_core.core.tests.helpers import (
    create_pat,
    override_waldur_core_settings,
    present,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CustomerRole,
    ProjectRole,
)
from waldur_core.structure.enums import ProjectKind
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts import (
    service_accounts as accounts_service_accounts,
)
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.enums import CourseAccountState
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.tests.utils import real_on_commit

COURSE_ACCOUNT_URL = "http://example.com/api/course-accounts"
COURSE_ACCOUNT_TOKEN_URL = "http://example.com/api/token"


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=True,  # Note: typo exists in original code
    COURSE_ACCOUNT_URL=COURSE_ACCOUNT_URL,
    COURSE_ACCOUNT_TOKEN_URL=COURSE_ACCOUNT_TOKEN_URL,
    COURSE_ACCOUNT_TOKEN_CLIENT_ID="test-client-id",
    COURSE_ACCOUNT_TOKEN_SECRET="test-client-secret",
)
@ddt
class CourseAccountPermissionTest(test.APITestCase):
    @classmethod
    def setUpTestData(cls):
        cls.fixture = fixtures.MarketplaceFixture()
        cls.test_user = cls.fixture.user

        # Create a course project for course accounts
        cls.course_project = structure_factories.ProjectFactory(
            customer=cls.fixture.project.customer,
            kind=ProjectKind.COURSE,
            end_date=datetime.date.today() + datetime.timedelta(days=30),
        )

        # Add MANAGE_COURSE_ACCOUNT permission to relevant roles
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        ProjectRole.MANAGER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        ProjectRole.ADMIN.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)

        # Setup users with appropriate roles for both projects
        cls.fixture.project.add_user(cls.fixture.manager, ProjectRole.MANAGER)
        cls.fixture.project.add_user(cls.fixture.admin, ProjectRole.ADMIN)
        cls.fixture.project.customer.add_user(cls.fixture.owner, ProjectRole.MANAGER)

        # Add users to course project as well
        cls.course_project.add_user(cls.fixture.manager, ProjectRole.MANAGER)
        cls.course_project.add_user(cls.fixture.admin, ProjectRole.ADMIN)
        cls.course_project.add_user(cls.fixture.owner, ProjectRole.MANAGER)

    def setUp(self):
        # Setup respx for API mocking
        respx.start()

        # Mock course account API responses
        self.test_username = "test_user"
        self.test_email = "test_user@example.com"
        self.test_token = "test-token"

        course_account_response = {
            "tempAccount": {
                "username": self.test_username,
                "email": self.test_email,
            }
        }

        # Mock token request
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": self.test_token})
        )

        # Mock course account creation
        respx.post(COURSE_ACCOUNT_URL).mock(
            return_value=httpx.Response(200, json=course_account_response)
        )

        # Mock course account deletion
        respx.put(COURSE_ACCOUNT_URL + f"/{self.test_user.username}/close").mock(
            return_value=httpx.Response(200, json={})
        )

        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "tempAccounts": [
                        {
                            "username": "test-username",
                        }
                    ]
                },
            )
        )

    def tearDown(self):
        respx.stop()
        super().tearDown()

    @data("staff", "manager", "admin", "owner")
    def test_user_can_create_course_account(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.post(
            url,
            {
                "project": self.course_project.uuid,
                "email": "test@example.com",
                "description": "Test course account",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        # Check that course account was created
        account = models.CourseAccount.objects.filter(
            project=self.course_project,
            email="test@example.com",
        ).first()
        assert account is not None
        # Check that user was created from API response
        self.assertEqual(present(account.user).username, self.test_username)
        self.assertEqual(present(account.user).email, self.test_email)

    @data("user", "customer_support", "member")
    def test_unauthorized_user_can_not_create_course_account(self, user):
        """Test that unauthorized user can't create course account"""
        self.client.force_authenticate(getattr(self.fixture, user))
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.post(
            url,
            {
                "project": self.course_project.uuid,
                "email": "test@example.com",
                "description": "Test course account",
            },
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            f"Expected status code 403, got: {response.status_code}. Response data: {response.data}",
        )

    @data("staff", "manager", "admin", "owner")
    def test_authorized_user_can_get_course_account(self, user):
        """Test that authorized user can get course account"""
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.get(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_200_OK,
            response.data,
        )

    @data("user", "customer_support", "member")
    def test_unauthorized_user_can_not_get_course_account(self, user):
        """Test that unauthorized user can't get course account"""
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.get(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_404_NOT_FOUND,
            f"Expected status code 404, got: {response.status_code}. Response data: {response.data}",
        )

    @data("staff", "manager", "admin", "owner")
    def test_authorized_user_can_delete_course_account(self, user):
        """Test that authorized user can request deletion of a course account.

        Closing happens asynchronously: the response is 202 and the account
        moves to PENDING, not CLOSED, until the task runs.
        """
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_202_ACCEPTED,
            response.data,
        )
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.PENDING)

    @data("user", "customer_support", "member")
    def test_unauthorized_user_can_not_delete_course_account(self, user):
        """Test that unauthorized user can't delete course account"""
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_404_NOT_FOUND,
            f"Expected status code 404, got: {response.status_code}. Response data: {response.data}",
        )

    def test_delete_course_account_sets_deactivation_reason(self):
        """Test that closing a course account sets deactivation_reason on the user."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_202_ACCEPTED,
            response.data,
        )

        accounts_tasks.close_course_account_task(account.uuid.hex)

        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)
        self.test_user.refresh_from_db()
        self.assertFalse(self.test_user.is_active)
        self.assertEqual(
            self.test_user.deactivation_reason,
            f"Course account {account.uuid} closed",
        )

    def test_delete_course_account_not_found_at_backend_sets_deactivation_reason(self):
        """Test that deactivation_reason is set when backend account is not found."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        # Override the GET mock to return 404 (account not found at backend)
        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(404)
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_202_ACCEPTED,
            response.data,
        )

        accounts_tasks.close_course_account_task(account.uuid.hex)

        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)
        self.test_user.refresh_from_db()
        self.assertFalse(self.test_user.is_active)
        self.assertEqual(
            self.test_user.deactivation_reason,
            f"Course account {account.uuid} not found at backend",
        )

    def test_delete_erred_course_account_without_user(self):
        """Deleting an ERRED account with no user (task never created one) must not crash."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=None,
            email="no-user@example.com",
            state=CourseAccountState.ERRED,
        )
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.PENDING)

        accounts_tasks.close_course_account_task(account.uuid.hex)

        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)

    def test_close_already_closed_course_account_is_noop(self):
        """Regression for CSCS-4K1: closing a CLOSED account must not raise.

        The project pre_delete handler iterates every CourseAccount on the
        project, including ones already in CLOSED, and re-closes them. The
        FSM rejects CLOSED→CLOSED, so without idempotency this surfaces as a
        500 on the order callback that triggered the cascade.
        """
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.CLOSED,
        )
        accounts_service_accounts.close_course_account(account)
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)

    def test_project_deletion_with_closed_course_account_does_not_crash(self):
        """Regression for CSCS-4K1: deleting a project that has a CLOSED
        course account must not raise TransitionNotAllowed."""
        factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.CLOSED,
        )
        self.course_project.delete()

    def test_update_operations_are_disabled(self):
        """Test that update operations are disabled"""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)

        # Test partial update
        response = self.client.patch(url, {"description": "Updated description"})
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

        # Test full update
        response = self.client.put(
            url,
            {
                "project": self.fixture.project.uuid,
                "user": self.test_user.uuid,
                "email": "updated@example.com",
                "description": "Updated description",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)

    def test_list_course_accounts_filtering_by_project(self):
        """Test that course accounts can be filtered by project"""
        self.client.force_authenticate(self.fixture.staff)

        # Create accounts in different projects
        account1 = factories.CourseAccountFactory(project=self.course_project)
        other_project = structure_factories.ProjectFactory(kind=ProjectKind.COURSE)
        factories.CourseAccountFactory(project=other_project)

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"project_uuid": self.course_project.uuid.hex})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(account1.uuid))

    def test_list_course_accounts_filtering_by_state(self):
        """Test that course accounts can be filtered by state"""
        self.client.force_authenticate(self.fixture.staff)

        # Create accounts with different states
        account1 = factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.OK
        )
        factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.CLOSED
        )

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"state": CourseAccountState.OK.name})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(account1.uuid))

    def test_list_course_accounts_filtering_by_email(self):
        """Test that course accounts can be filtered by email"""
        self.client.force_authenticate(self.fixture.staff)

        # Create accounts with different emails
        account1 = factories.CourseAccountFactory(
            project=self.course_project, email="test@example.com"
        )
        factories.CourseAccountFactory(
            project=self.course_project, email="other@example.com"
        )

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"email": "test"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(account1.uuid))

    def test_course_account_state_transitions(self):
        """Test course account state transitions"""
        account = factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.OK
        )

        # Test OK -> CLOSED transition
        account.set_state_closed()
        self.assertEqual(account.state, CourseAccountState.CLOSED)

        # Create another account to test ERRED -> OK transition
        account2 = factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.ERRED
        )
        account2.set_state_ok()
        self.assertEqual(account2.state, CourseAccountState.OK)

    def test_staff_can_see_all_course_accounts(self):
        """Test that staff users can see all course accounts"""
        self.client.force_authenticate(self.fixture.staff)

        # Create accounts in different projects
        factories.CourseAccountFactory(project=self.course_project)
        other_project = structure_factories.ProjectFactory(kind=ProjectKind.COURSE)
        factories.CourseAccountFactory(project=other_project)

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_project_user_can_only_see_own_project_accounts(self):
        """Test that project users can only see accounts from their projects"""
        self.client.force_authenticate(self.fixture.manager)

        # Create account in user's project
        account1 = factories.CourseAccountFactory(project=self.course_project)

        # Create account in different project
        other_project = structure_factories.ProjectFactory(kind=ProjectKind.COURSE)
        factories.CourseAccountFactory(project=other_project)

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["uuid"], str(account1.uuid))

    @data("staff", "manager", "admin", "owner")
    def test_authorized_user_can_retry_erred_course_account(self, user):
        """Test that authorized user can retry an ERRED course account."""
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.ERRED,
            error_message="External API error",
            error_traceback="Traceback ...",
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"
        response = self.client.post(url)
        self.assertEqual(
            response.status_code,
            status.HTTP_202_ACCEPTED,
            response.data,
        )
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.PENDING)
        self.assertEqual(account.error_message, "")
        self.assertEqual(account.error_traceback, "")

    @data("user", "customer_support", "member")
    def test_unauthorized_user_can_not_retry_course_account(self, user):
        """Test that unauthorized user can't retry a course account."""
        self.client.force_authenticate(getattr(self.fixture, user))
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.ERRED,
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"
        response = self.client.post(url)
        self.assertIn(
            response.status_code,
            [status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND],
            f"Expected 403 or 404, got: {response.status_code}. Response data: {response.data}",
        )

    def test_retry_ok_course_account_returns_conflict(self):
        """Test that retrying an OK account returns 409 Conflict."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.OK,
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_retry_closed_course_account_returns_conflict(self):
        """Test that retrying a CLOSED account returns 409 Conflict."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.CLOSED,
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_retry_erred_account_with_user_reattempts_close_not_create(self):
        """An ERRED account with a user already failed while closing, not
        while creating (create_course_account_task only sets .user on
        success) - retry must re-attempt the close, not create a second
        backend account for the same person."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.ERRED,
            error_message="close failed",
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"

        with patch.object(
            accounts_tasks.close_course_account_task, "delay"
        ) as mock_close:
            with patch.object(
                accounts_tasks.create_course_account_task, "delay"
            ) as mock_create:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_close.assert_called_once_with(account.uuid.hex)
        mock_create.assert_not_called()

    def test_retry_erred_account_without_user_reattempts_create(self):
        """An ERRED account with no user never finished creation - retry
        must re-attempt create, not close."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=None,
            email="no-user@example.com",
            state=CourseAccountState.ERRED,
            error_message="create failed",
        )
        url = factories.CourseAccountFactory.get_url(account) + "retry/"

        with patch.object(
            accounts_tasks.close_course_account_task, "delay"
        ) as mock_close:
            with patch.object(
                accounts_tasks.create_course_account_task, "delay"
            ) as mock_create:
                with self.captureOnCommitCallbacks(execute=True):
                    response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_create.assert_called_once_with(
            account.uuid.hex, self.fixture.staff.username
        )
        mock_close.assert_not_called()

    def test_destroy_schedules_close_task_via_on_commit(self):
        """Test that destroy() actually registers the task through
        transaction.on_commit + .delay(), not just that the task function
        works when called directly (which every other destroy test does)."""
        self.client.force_authenticate(self.fixture.staff)
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
        )
        url = factories.CourseAccountFactory.get_url(account)

        with patch.object(
            accounts_tasks.close_course_account_task, "delay"
        ) as mock_delay:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.delete(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_delay.assert_called_once_with(account.uuid.hex)


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=True,  # Note: typo exists in original code
    COURSE_ACCOUNT_URL=COURSE_ACCOUNT_URL,
    COURSE_ACCOUNT_TOKEN_URL=COURSE_ACCOUNT_TOKEN_URL,
    COURSE_ACCOUNT_TOKEN_CLIENT_ID="test-client-id",
    COURSE_ACCOUNT_TOKEN_SECRET="test-client-secret",
)
class CourseAccountHandlerTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()

        # Setup respx for API mocking
        respx.start()

        # Mock course account API responses
        self.test_username = "test_user"
        self.test_email = "test_user@example.com"
        self.test_token = "test-token"
        self.test_user = self.fixture.user

        # Mock token request
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": self.test_token})
        )

        # Create a course project for course accounts
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer, kind=ProjectKind.COURSE
        )

    def tearDown(self):
        respx.stop()
        super().tearDown()

    def test_course_accounts_closed_when_project_deleted_with_valid_token(self):
        """Test that course accounts are closed when project is deleted and API token is available"""
        # Create course accounts in the project
        account1 = factories.CourseAccountFactory(
            project=self.course_project,
            state=CourseAccountState.OK,
            user=self.test_user,
        )
        account2 = factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.OK
        )

        # Mock GET requests to check if accounts exist
        respx.get(COURSE_ACCOUNT_URL + f"/{present(account1.user).username}").mock(
            return_value=httpx.Response(
                200,
                json={"tempAccounts": [{"username": present(account1.user).username}]},
            )
        )
        respx.get(COURSE_ACCOUNT_URL + f"/{present(account2.user).username}").mock(
            return_value=httpx.Response(
                200,
                json={"tempAccounts": [{"username": present(account2.user).username}]},
            )
        )

        # Mock successful close account calls
        respx.put(
            COURSE_ACCOUNT_URL + f"/{present(account1.user).username}/close"
        ).mock(return_value=httpx.Response(200, json={}))
        respx.put(
            COURSE_ACCOUNT_URL + f"/{present(account2.user).username}/close"
        ).mock(return_value=httpx.Response(200, json={}))

        # Delete the project - this schedules one batch close task for the
        # whole project, via transaction.on_commit, to run after the
        # deleting transaction commits rather than inline in the pre_delete
        # signal. One task per project (not one per account) so the API
        # token is fetched once for every account it closes.
        with patch.object(
            accounts_tasks.close_course_accounts_task,
            "delay",
            side_effect=accounts_tasks.close_course_accounts_task,
        ):
            with real_on_commit(), self.captureOnCommitCallbacks(execute=True):
                self.course_project.delete()

        # Verify that close account API was called for each account
        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 2)

        # Verify the token was fetched once for the whole batch, not once
        # per account.
        token_requests = [
            call
            for call in respx.calls
            if str(call.request.url) == COURSE_ACCOUNT_TOKEN_URL
        ]
        self.assertEqual(len(token_requests), 1)

    def test_course_accounts_handler_skips_when_token_request_fails(self):
        """Test that a token failure skips the whole project's batch.

        The token is fetched once for every account in the project, so a
        token failure means none of them can be attempted - unlike a
        per-account backend failure, which only fails that one account.
        """
        account = factories.CourseAccountFactory(
            project=self.course_project, state=CourseAccountState.OK
        )

        # Mock failed token request
        respx.reset()
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(500, json={"error": "Internal server error"})
        )

        with patch.object(
            accounts_tasks.close_course_accounts_task,
            "delay",
            side_effect=accounts_tasks.close_course_accounts_task,
        ):
            with real_on_commit(), self.captureOnCommitCallbacks(execute=True):
                self.course_project.delete()

        # Verify no close account requests were made since token failed
        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 0)

        # The project is removed, so nothing will run this batch again: the
        # account is marked ERRED with the token error rather than left OK,
        # which would claim it is still open and hide that it never closed.
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.ERRED)
        self.assertIn("token", account.error_message)

    def test_course_accounts_handler_processes_account_not_found_case(self):
        """Test handler behavior when course account is not found in remote API"""
        # Create course account in the project
        account = factories.CourseAccountFactory(
            project=self.course_project,
            state=CourseAccountState.OK,
            user=self.test_user,
        )

        # Mock GET request to return 404 (account not found)
        respx.get(COURSE_ACCOUNT_URL + f"/{present(account.user).username}").mock(
            return_value=httpx.Response(404, json={"error": "Account not found"})
        )

        # Delete the project - this should trigger the handler
        with patch.object(
            accounts_tasks.close_course_accounts_task,
            "delay",
            side_effect=accounts_tasks.close_course_accounts_task,
        ):
            with real_on_commit(), self.captureOnCommitCallbacks(execute=True):
                self.course_project.delete()

        # Verify no close request was made since account wasn't found
        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 0)

        # Verify the account is now in CLOSED state locally
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.CLOSED)

        # Verify the user is deactivated
        present(account.user).refresh_from_db()
        self.assertFalse(present(account.user).is_active)

    def test_course_accounts_handler_only_processes_project_accounts(self):
        """Test that handler only processes accounts belonging to the deleted project"""
        # Create course accounts in the project being deleted
        account1 = factories.CourseAccountFactory(
            project=self.course_project,
            state=CourseAccountState.OK,
            user=self.test_user,
        )

        # Create course accounts in a different project
        other_project = structure_factories.ProjectFactory(kind=ProjectKind.COURSE)
        account2 = factories.CourseAccountFactory(
            project=other_project, state=CourseAccountState.OK
        )

        # Mock GET request for the account that will be processed
        respx.get(COURSE_ACCOUNT_URL + f"/{present(account1.user).username}").mock(
            return_value=httpx.Response(
                200,
                json={"tempAccounts": [{"username": present(account1.user).username}]},
            )
        )

        # Mock close account calls
        respx.put(
            COURSE_ACCOUNT_URL + f"/{present(account1.user).username}/close"
        ).mock(return_value=httpx.Response(200, json={}))
        respx.put(
            COURSE_ACCOUNT_URL + f"/{present(account2.user).username}/close"
        ).mock(return_value=httpx.Response(200, json={}))

        # Delete only the first project
        with patch.object(
            accounts_tasks.close_course_accounts_task,
            "delay",
            side_effect=accounts_tasks.close_course_accounts_task,
        ):
            with real_on_commit(), self.captureOnCommitCallbacks(execute=True):
                self.course_project.delete()

        # Verify only the first account's close was attempted
        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 1)
        self.assertIn(
            present(account1.user).username, str(close_requests[0].request.url)
        )

    def test_hard_delete_captures_account_details_for_the_task(self):
        """Test that the handler passes uuid/username/user_id, not just uuid.

        CourseAccount.project is CASCADE, so Project.delete(soft=False)
        (Customer.delete() once no active projects remain, or the admin's
        "hard-delete soft-deleted projects" action) removes the local row
        before the scheduled task actually runs - a real Celery worker only
        picks the task up after the deleting transaction has committed, by
        which point the row is gone. So the handler must capture what the
        task needs while the row still exists (during pre_delete, before
        any row is deleted), not just its uuid.
        """
        account = factories.CourseAccountFactory(
            project=self.course_project,
            state=CourseAccountState.OK,
            user=self.test_user,
        )

        with patch.object(
            accounts_tasks.close_course_accounts_task, "delay"
        ) as mock_delay:
            with self.captureOnCommitCallbacks(execute=False):
                self.course_project.delete(soft=False)

        mock_delay.assert_called_once_with(
            [
                {
                    "uuid": account.uuid.hex,
                    "username": self.test_user.username,
                    "user_id": self.test_user.pk,
                }
            ]
        )

    def test_close_accounts_task_closes_backend_account_with_local_row_already_gone(
        self,
    ):
        """Test the task side of the same scenario directly: given account
        details for a uuid that no longer resolves to a local row (as a real
        worker would see after a hard delete's transaction has committed),
        the task still closes the account at the backend and deactivates the
        user - using the passed-in user_id, since there is no local
        CourseAccount row left to update.
        """
        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(
                200, json={"tempAccounts": [{"username": self.test_user.username}]}
            )
        )
        respx.put(COURSE_ACCOUNT_URL + f"/{self.test_user.username}/close").mock(
            return_value=httpx.Response(200, json={})
        )

        missing_uuid_hex = uuid.uuid4().hex
        accounts_tasks.close_course_accounts_task(
            [
                {
                    "uuid": missing_uuid_hex,
                    "username": self.test_user.username,
                    "user_id": self.test_user.pk,
                }
            ]
        )

        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 1)
        self.assertIn(self.test_user.username, str(close_requests[0].request.url))

        self.test_user.refresh_from_db()
        self.assertFalse(self.test_user.is_active)
        self.assertEqual(
            self.test_user.deactivation_reason,
            f"Course account for {self.test_user.username} closed",
        )

    def test_deactivation_with_local_row_gone_runs_user_deactivation_handlers(
        self,
    ):
        """The deactivation is a save, so what reacts to it (here, revoking
        personal access tokens) runs as for any other deactivation."""
        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(
                200, json={"tempAccounts": [{"username": self.test_user.username}]}
            )
        )
        respx.put(COURSE_ACCOUNT_URL + f"/{self.test_user.username}/close").mock(
            return_value=httpx.Response(200, json={})
        )
        pat, _ = create_pat(self.test_user)

        accounts_tasks.close_course_accounts_task(
            [
                {
                    "uuid": uuid.uuid4().hex,
                    "username": self.test_user.username,
                    "user_id": self.test_user.pk,
                }
            ]
        )

        pat.refresh_from_db()
        self.assertFalse(pat.is_active)

    def test_closing_keeps_the_reason_of_a_user_already_deactivated(self):
        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(
                200, json={"tempAccounts": [{"username": self.test_user.username}]}
            )
        )
        respx.put(COURSE_ACCOUNT_URL + f"/{self.test_user.username}/close").mock(
            return_value=httpx.Response(200, json={})
        )
        self.test_user.is_active = False
        self.test_user.deactivation_reason = "Left the organisation"
        self.test_user.save(update_fields=["is_active", "deactivation_reason"])

        accounts_tasks.close_course_accounts_task(
            [
                {
                    "uuid": uuid.uuid4().hex,
                    "username": self.test_user.username,
                    "user_id": self.test_user.pk,
                }
            ]
        )

        self.test_user.refresh_from_db()
        self.assertEqual(self.test_user.deactivation_reason, "Left the organisation")

    def test_course_accounts_handler_no_op_when_no_accounts(self):
        """Test that handler works correctly when project has no course accounts"""
        # No course accounts created for this project

        # Delete the project - this should trigger the handler but do nothing
        self.course_project.delete()

        # Verify no close account requests were made
        close_requests = [
            call
            for call in respx.calls
            if call.request.method == "PUT" and "/close" in str(call.request.url)
        ]
        self.assertEqual(len(close_requests), 0)

    def test_course_account_creation_api_error_handling(self):
        """Test that HTTP errors during course account creation are properly handled"""
        self.client.force_authenticate(self.fixture.staff)

        # Mock API to return HTTP error
        respx.reset()
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": self.test_token})
        )
        respx.post(COURSE_ACCOUNT_URL).mock(
            return_value=httpx.Response(500, json={"error": "Internal server error"})
        )

        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.post(
            url,
            {
                "project": self.course_project.uuid,
                "email": "test@example.com",
                "description": "Test course account",
            },
        )

        # The API should return an error status due to the HTTP 500 from external service
        # The exception is caught and converted to a 400 Bad Request
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # No course account should be created in the database
        account = models.CourseAccount.objects.filter(
            project=self.course_project,
            email="test@example.com",
        ).first()
        self.assertIsNone(account)

    def test_course_account_deletion_api_error_handling(self):
        """Test that HTTP errors during course account closing are properly handled.

        The DELETE request itself always accepts (202, PENDING) since it only
        schedules the task; the backend error surfaces once the task runs.
        """
        self.client.force_authenticate(self.fixture.staff)

        # Create a course account to delete
        account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.test_user,
            state=CourseAccountState.OK,
        )

        # Mock API to return HTTP error during deletion
        respx.reset()
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": self.test_token})
        )
        respx.get(COURSE_ACCOUNT_URL + f"/{self.test_user.username}").mock(
            return_value=httpx.Response(
                200,
                json={
                    "tempAccounts": [
                        {
                            "username": self.test_user.username,
                        }
                    ]
                },
            )
        )
        respx.put(COURSE_ACCOUNT_URL + f"/{self.test_user.username}/close").mock(
            return_value=httpx.Response(500, json={"error": "Internal server error"})
        )

        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)
        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.PENDING)

        accounts_tasks.close_course_account_task(account.uuid.hex)

        account.refresh_from_db()
        self.assertEqual(account.state, CourseAccountState.ERRED)
        self.assertIsNotNone(account.error_message)
        self.assertIsNotNone(account.error_traceback)
        self.assertIn("Internal server error", account.error_message)


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=True,
    COURSE_ACCOUNT_URL=COURSE_ACCOUNT_URL,
    COURSE_ACCOUNT_TOKEN_URL=COURSE_ACCOUNT_TOKEN_URL,
    COURSE_ACCOUNT_TOKEN_CLIENT_ID="test-client-id",
    COURSE_ACCOUNT_TOKEN_SECRET="test-client-secret",
)
@ddt
class CourseAccountBulkCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()

        # Setup respx for API mocking
        respx.start()

        # Mock token request
        self.test_token = "test-token"
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": self.test_token})
        )

        # Create a course project for course accounts
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            end_date=datetime.date.today() + datetime.timedelta(days=30),
        )

        # Add MANAGE_COURSE_ACCOUNT permission to relevant roles
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        ProjectRole.MANAGER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        ProjectRole.ADMIN.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)

        # Setup users with appropriate roles for course project
        self.course_project.add_user(self.fixture.manager, ProjectRole.MANAGER)
        self.course_project.add_user(self.fixture.admin, ProjectRole.ADMIN)
        self.course_project.customer.add_user(self.fixture.owner, CustomerRole.OWNER)

        # Setup URL for bulk creation
        self.bulk_url = factories.CourseAccountFactory.get_list_url() + "create_bulk/"

    def tearDown(self):
        respx.stop()
        super().tearDown()

    @data("staff", "manager", "admin", "owner")
    def test_authorized_user_can_bulk_create_course_accounts(self, user):
        """Test that authorized users can bulk create course accounts.

        The endpoint returns 202 immediately with PENDING accounts;
        the external API calls happen asynchronously via Celery tasks.
        """
        self.client.force_authenticate(getattr(self.fixture, user))

        payload = {
            "course_accounts": [
                {"email": "test1@example.com", "description": "Test account 1"},
                {"email": "test2@example.com", "description": "Test account 2"},
                {"email": "test3@example.com", "description": ""},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED, response.data)

        # Verify all accounts were created in PENDING state
        accounts = models.CourseAccount.objects.filter(project=self.course_project)
        self.assertEqual(accounts.count(), 3)
        self.assertTrue(accounts.filter(state=CourseAccountState.PENDING).count() == 3)

        # Verify response structure
        self.assertIsInstance(response.data, list)
        self.assertEqual(len(response.data), 3)
        for i, account_data in enumerate(response.data, 1):
            self.assertIn("uuid", account_data)
            self.assertIn("email", account_data)
            self.assertEqual(account_data["email"], f"test{i}@example.com")
            self.assertEqual(account_data["state"], "Pending")

    @data("user", "customer_support", "member")
    def test_unauthorized_user_cannot_bulk_create_course_accounts(self, user):
        """Test that unauthorized users cannot bulk create course accounts"""
        self.client.force_authenticate(getattr(self.fixture, user))

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "Test account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)

    def test_bulk_create_validates_project_uuid(self):
        """Test that bulk create validates project UUID"""
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "Test account"},
            ],
            "project": "invalid-uuid",
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project", response.data)

    def test_bulk_create_validates_email_format(self):
        """Test that bulk create validates email format"""
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [
                {"email": "invalid-email", "description": "Test account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("course_accounts", response.data)

    def test_bulk_create_requires_course_project(self):
        """Test that bulk create requires a course project (not regular project)"""
        self.client.force_authenticate(self.fixture.staff)

        # Create a non-course project
        regular_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.DEFAULT,
        )

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "Test account"},
            ],
            "project": str(regular_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project", response.data)

    def test_bulk_create_requires_project_end_date(self):
        """Test that bulk create requires project to have an end_date"""
        self.client.force_authenticate(self.fixture.staff)

        # Create a course project without end_date
        project_no_end_date = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            end_date=None,
        )

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "Test account"},
            ],
            "project": str(project_no_end_date.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_bulk_create_handles_api_errors(self):
        """Test that bulk create returns 202 immediately; API errors surface in the task.

        The view creates PENDING accounts and returns before calling the external API.
        External API failures are handled by the background Celery task.
        """
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "Test account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        # Account is created in PENDING state (external API call deferred to task)
        accounts = models.CourseAccount.objects.filter(project=self.course_project)
        self.assertEqual(accounts.count(), 1)
        self.assertEqual(present(accounts.first()).state, CourseAccountState.PENDING)

        # Response contains the pending account
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["email"], "test@example.com")
        self.assertEqual(response.data[0]["state"], "Pending")

    def test_bulk_create_with_empty_course_accounts_list(self):
        """Test bulk create with empty course accounts list"""
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("course_accounts", response.data)

    def test_bulk_create_deduplicates_emails_in_request(self):
        """Test that duplicate emails in the same request are deduplicated."""
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [
                {"email": "test@example.com", "description": "First account"},
                {"email": "test@example.com", "description": "Duplicate account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        # Only one account created (duplicate skipped)
        accounts = models.CourseAccount.objects.filter(
            project=self.course_project, email="test@example.com"
        )
        self.assertEqual(accounts.count(), 1)
        self.assertEqual(len(response.data), 1)

    def test_bulk_create_skips_already_existing_emails(self):
        """Test that emails already in Waldur for the project are skipped."""
        self.client.force_authenticate(self.fixture.staff)

        # Pre-create an account for this email
        models.CourseAccount.objects.create(
            project=self.course_project,
            email="existing@example.com",
            state=CourseAccountState.OK,
        )

        payload = {
            "course_accounts": [
                {"email": "existing@example.com", "description": "Already exists"},
                {"email": "new@example.com", "description": "New account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        # Only the new account is created
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["email"], "new@example.com")
        self.assertEqual(
            models.CourseAccount.objects.filter(project=self.course_project).count(),
            2,  # pre-existing + new
        )

    def test_bulk_create_with_mixed_valid_and_invalid_data(self):
        """Test bulk create returns all accounts in PENDING state immediately.

        External API validation (e.g., blocked email domains) is reported
        by the background task, not by the HTTP response.
        """
        self.client.force_authenticate(self.fixture.staff)

        payload = {
            "course_accounts": [
                {"email": "valid@example.com", "description": "Valid account"},
                {"email": "other@example.com", "description": "Other account"},
            ],
            "project": str(self.course_project.uuid),
        }

        response = self.client.post(self.bulk_url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

        # Both accounts created in PENDING state
        accounts = models.CourseAccount.objects.filter(project=self.course_project)
        self.assertEqual(accounts.count(), 2)
        self.assertTrue(accounts.filter(state=CourseAccountState.PENDING).count() == 2)

        self.assertEqual(len(response.data), 2)


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=False,  # Disable API calls for these tests
)
class CourseAccountDateFieldsTest(test.APITestCase):
    """Test for CourseAccount serializer project date fields"""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.start_date = datetime.date(2024, 1, 1)
        self.end_date = datetime.date(2024, 12, 31)

        # Create a course project with specific start and end dates
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=self.start_date,
            end_date=self.end_date,
        )

        # Create a course account
        self.course_account = factories.CourseAccountFactory(
            project=self.course_project, email="test@example.com"
        )

        # Add permissions
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        self.fixture.project.customer.add_user(self.fixture.owner, CustomerRole.OWNER)

    def test_serializer_includes_project_date_fields(self):
        """Test that serializer returns project_start_date and project_end_date fields"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_url(self.course_account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("project_start_date", response.data)
        self.assertIn("project_end_date", response.data)
        self.assertIn("project_slug", response.data)

        # Check the date values are correctly formatted
        self.assertEqual(response.data["project_start_date"], self.start_date)
        self.assertEqual(response.data["project_end_date"], self.end_date)

    def test_list_includes_project_date_fields(self):
        """Test that list endpoint includes project date fields"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreater(len(response.data), 0)

        account_data = response.data[0]
        self.assertIn("project_start_date", account_data)
        self.assertIn("project_end_date", account_data)
        self.assertIn("project_slug", account_data)

    def test_project_dates_are_read_only(self):
        """Test that project date fields are read-only and cannot be modified"""
        # The project date fields are read-only, meaning they come from the related project
        # and cannot be set directly when creating a course account.
        # We verify this by checking that the serializer correctly retrieves dates from the project.
        self.client.force_authenticate(self.fixture.staff)

        # Verify that the dates in the response come from the project
        url = factories.CourseAccountFactory.get_url(self.course_account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["project_start_date"], self.start_date)
        self.assertEqual(response.data["project_end_date"], self.end_date)

    def test_null_project_start_date(self):
        """Test that null project start_date is serialized as null"""
        project_no_start = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=None,
            end_date=datetime.date.today() + datetime.timedelta(days=30),
        )

        account = factories.CourseAccountFactory(
            project=project_no_start, email="nostart@example.com"
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["project_start_date"])
        self.assertIsNotNone(response.data["project_end_date"])

    def test_null_project_end_date(self):
        """Test that null project end_date is serialized as null"""
        project_no_end = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=datetime.date.today(),
            end_date=None,
        )

        account = factories.CourseAccountFactory(
            project=project_no_end, email="noend@example.com"
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.data["project_start_date"])
        self.assertIsNone(response.data["project_end_date"])

    def test_both_project_dates_null(self):
        """Test that both null project dates are serialized as null"""
        project_no_dates = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=None,
            end_date=None,
        )

        account = factories.CourseAccountFactory(
            project=project_no_dates, email="nodates@example.com"
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_url(account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["project_start_date"])
        self.assertIsNone(response.data["project_end_date"])

    def test_list_with_null_project_dates(self):
        """Test that list endpoint handles accounts with null project dates"""
        project_no_dates = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=None,
            end_date=None,
        )

        factories.CourseAccountFactory(
            project=project_no_dates, email="nulldates@example.com"
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should return both accounts (one with dates, one without) without errors
        self.assertEqual(len(response.data), 2)
        null_account = next(
            a for a in response.data if a["email"] == "nulldates@example.com"
        )
        self.assertIsNone(null_account["project_start_date"])
        self.assertIsNone(null_account["project_end_date"])


class CourseAccountNullUserTest(test.APITestCase):
    """Test for CourseAccount serializer when the linked user is None.

    user is SET_NULL on delete, so a course account left over from a failed
    or partial close (see test_delete_erred_course_account_without_user) can
    have user=None while still being listed. user_uuid/username must come
    back as null rather than being dropped from the payload entirely - a
    dropped key crashes typed API clients (waldur-api-client) that expect it.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
        )
        self.account = factories.CourseAccountFactory(
            project=self.course_project,
            user=None,
            email="orphaned@example.com",
            state=CourseAccountState.CLOSED,
        )
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        self.fixture.project.customer.add_user(self.fixture.owner, CustomerRole.OWNER)

    def test_retrieve_serializes_null_user_as_none(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_url(self.account)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("user_uuid", response.data)
        self.assertIn("username", response.data)
        self.assertIsNone(response.data["user_uuid"])
        self.assertIsNone(response.data["username"])

    def test_list_serializes_null_user_as_none(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        account_data = next(
            a for a in response.data if a["email"] == "orphaned@example.com"
        )
        self.assertIn("user_uuid", account_data)
        self.assertIn("username", account_data)
        self.assertIsNone(account_data["user_uuid"])
        self.assertIsNone(account_data["username"])


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=False,  # Disable API calls for these tests
)
class CourseAccountDateFilterTest(test.APITestCase):
    """Test filtering CourseAccounts by project start and end dates"""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()

        # Create course projects with different date ranges
        self.project_jan = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=datetime.date(2024, 1, 1),
            end_date=datetime.date(2024, 1, 31),
        )

        self.project_jun = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=datetime.date(2024, 6, 1),
            end_date=datetime.date(2024, 6, 30),
        )

        self.project_dec = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            start_date=datetime.date(2024, 12, 1),
            end_date=datetime.date(2024, 12, 31),
        )

        # Create course accounts for each project
        self.account_jan = factories.CourseAccountFactory(
            project=self.project_jan, email="jan@example.com"
        )
        self.account_jun = factories.CourseAccountFactory(
            project=self.project_jun, email="jun@example.com"
        )
        self.account_dec = factories.CourseAccountFactory(
            project=self.project_dec, email="dec@example.com"
        )

        # Add permissions
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        self.fixture.project.customer.add_user(self.fixture.owner, CustomerRole.OWNER)

    def test_filter_by_project_start_date_after(self):
        """Test filtering accounts by project start date after a given date"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Get accounts with projects starting after May 1, 2024
        response = self.client.get(url, {"project_start_date_after": "2024-05-01"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        emails = [account["email"] for account in response.data]
        self.assertIn("jun@example.com", emails)
        self.assertIn("dec@example.com", emails)
        self.assertNotIn("jan@example.com", emails)

    def test_filter_by_project_start_date_before(self):
        """Test filtering accounts by project start date before a given date"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Get accounts with projects starting before July 1, 2024
        response = self.client.get(url, {"project_start_date_before": "2024-07-01"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        emails = [account["email"] for account in response.data]
        self.assertIn("jan@example.com", emails)
        self.assertIn("jun@example.com", emails)
        self.assertNotIn("dec@example.com", emails)

    def test_filter_by_project_end_date_after(self):
        """Test filtering accounts by project end date after a given date"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Get accounts with projects ending after February 1, 2024
        response = self.client.get(url, {"project_end_date_after": "2024-02-01"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        emails = [account["email"] for account in response.data]
        self.assertIn("jun@example.com", emails)
        self.assertIn("dec@example.com", emails)
        self.assertNotIn("jan@example.com", emails)

    def test_filter_by_project_end_date_before(self):
        """Test filtering accounts by project end date before a given date"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Get accounts with projects ending before November 1, 2024
        response = self.client.get(url, {"project_end_date_before": "2024-11-01"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        emails = [account["email"] for account in response.data]
        self.assertIn("jan@example.com", emails)
        self.assertIn("jun@example.com", emails)
        self.assertNotIn("dec@example.com", emails)

    def test_filter_by_date_range(self):
        """Test filtering accounts by a date range using both min and max"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Get accounts with projects starting between March and August 2024
        response = self.client.get(
            url,
            {
                "project_start_date_after": "2024-03-01",
                "project_start_date_before": "2024-08-01",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["email"], "jun@example.com")

    def test_combine_date_filters_with_other_filters(self):
        """Test combining date filters with other existing filters"""
        # Create another account for June project
        factories.CourseAccountFactory(
            project=self.project_jun, email="jun2@example.com"
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Filter by both project dates and email
        response = self.client.get(
            url,
            {
                "project_start_date_after": "2024-05-01",
                "email": "jun2",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["email"], "jun2@example.com")

    def test_filter_with_invalid_date_format(self):
        """Test that invalid date format is handled gracefully"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Try with invalid date format
        response = self.client.get(url, {"project_start_date_after": "not-a-date"})

        # Should return 400 Bad Request or ignore the filter
        # The exact behavior depends on the filter implementation
        self.assertIn(
            response.status_code, [status.HTTP_400_BAD_REQUEST, status.HTTP_200_OK]
        )


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=False,  # Disable API calls for these tests
)
class CourseAccountOrderingTest(test.APITestCase):
    """Test ordering CourseAccounts using the OrderingFilter"""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()

        # Create course accounts with different attributes
        self.project1 = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            name="Alpha Project",
            start_date=datetime.date(2024, 1, 1),
            end_date=datetime.date(2024, 12, 31),
        )

        self.project2 = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            name="Beta Project",
            start_date=datetime.date(2024, 6, 1),
            end_date=datetime.date(2024, 6, 30),
        )

        # Create users with different usernames
        self.user1 = structure_factories.UserFactory(username="alice")
        self.user2 = structure_factories.UserFactory(username="bob")

        # Create course accounts with different attributes
        self.account1 = factories.CourseAccountFactory(
            project=self.project1,
            user=self.user1,
            email="alice@example.com",
            state=CourseAccountState.OK,
        )

        # Use freezegun or manual created field update to ensure different created times
        self.account2 = factories.CourseAccountFactory(
            project=self.project2,
            user=self.user2,
            email="bob@example.com",
            state=CourseAccountState.CLOSED,
        )

        # Add permissions
        CustomerRole.OWNER.add_permission(PermissionEnum.MANAGE_COURSE_ACCOUNT)
        self.fixture.project.customer.add_user(self.fixture.owner, CustomerRole.OWNER)

    def test_order_by_created_ascending(self):
        """Test ordering by created date in ascending order"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "created"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # First created account should come first
        self.assertEqual(response.data[0]["email"], "alice@example.com")
        self.assertEqual(response.data[1]["email"], "bob@example.com")

    def test_order_by_created_descending(self):
        """Test ordering by created date in descending order"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "-created"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # Last created account should come first
        self.assertEqual(response.data[0]["email"], "bob@example.com")
        self.assertEqual(response.data[1]["email"], "alice@example.com")

    def test_order_by_email(self):
        """Test ordering by email"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "email"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # Alphabetically: alice@example.com comes before bob@example.com
        self.assertEqual(response.data[0]["email"], "alice@example.com")
        self.assertEqual(response.data[1]["email"], "bob@example.com")

    def test_order_by_username(self):
        """Test ordering by username using the field alias"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "username"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # Alphabetically: alice comes before bob
        self.assertEqual(response.data[0]["username"], "alice")
        self.assertEqual(response.data[1]["username"], "bob")

    def test_order_by_project_name(self):
        """Test ordering by project name using the field alias"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "project_name"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # Alphabetically: Alpha Project comes before Beta Project
        self.assertEqual(response.data[0]["project_name"], "Alpha Project")
        self.assertEqual(response.data[1]["project_name"], "Beta Project")

    def test_order_by_project_start_date(self):
        """Test ordering by project start date"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "project_start_date"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # January 1 comes before June 1
        self.assertEqual(
            response.data[0]["project_start_date"], datetime.date(2024, 1, 1)
        )
        self.assertEqual(
            response.data[1]["project_start_date"], datetime.date(2024, 6, 1)
        )

    def test_order_by_state(self):
        """Test ordering by state"""
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()
        response = self.client.get(url, {"o": "state"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)
        # State OK (1) comes before CLOSED (2)
        self.assertEqual(response.data[0]["state"], "OK")
        self.assertEqual(response.data[1]["state"], "Closed")

    def test_multiple_ordering(self):
        """Test that multiple ordering parameters are handled correctly"""
        # Create additional account with same project but different email
        factories.CourseAccountFactory(
            project=self.project1,
            user=structure_factories.UserFactory(username="charlie"),
            email="charlie@example.com",
            state=CourseAccountState.OK,
        )

        self.client.force_authenticate(self.fixture.staff)
        url = factories.CourseAccountFactory.get_list_url()

        # Order by project_name, then by email
        response = self.client.get(url, {"o": "project_name,email"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)

        # First two should be from Alpha Project (ordered by email)
        self.assertEqual(response.data[0]["project_name"], "Alpha Project")
        self.assertEqual(response.data[0]["email"], "alice@example.com")
        self.assertEqual(response.data[1]["project_name"], "Alpha Project")
        self.assertEqual(response.data[1]["email"], "charlie@example.com")
        # Last should be from Beta Project
        self.assertEqual(response.data[2]["project_name"], "Beta Project")


class ExtractErrorDetailsFromHttpxErrorTest(test.APITestCase):
    """Unit tests for extract_error_details_from_httpx_error."""

    def _make_status_error(self, status_code, *, json_body=None, text=""):
        request = httpx.Request("POST", "http://example.com/api")
        if json_body is not None:
            response = httpx.Response(status_code, json=json_body, request=request)
        else:
            response = httpx.Response(status_code, text=text, request=request)
        return httpx.HTTPStatusError(
            f"Server error '{status_code}'", request=request, response=response
        )

    def test_status_error_with_json_body_returns_status_and_detail(self):
        exc = self._make_status_error(500, json_body={"detail": "DB connection failed"})
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertEqual(result, "Status code: 500, message: DB connection failed")

    def test_status_error_with_json_body_without_detail_key_returns_whole_body(self):
        exc = self._make_status_error(500, json_body={"code": "internal_error"})
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertEqual(
            result, "Status code: 500, message: {'code': 'internal_error'}"
        )

    def test_status_error_with_non_json_body_returns_raw_text_instead_of_crashing(self):
        # A bare 500 from an infra layer (gateway, k8s service) often isn't JSON at
        # all - exc.response.json() must not be called unguarded here, or this
        # blows up with a fresh, uncaught JSONDecodeError instead of recording
        # any error message.
        exc = self._make_status_error(500, text="<html>Internal Server Error</html>")
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertEqual(
            result, "Status code: 500, message: <html>Internal Server Error</html>"
        )

    def test_status_error_with_empty_body_returns_status_string(self):
        exc = self._make_status_error(500, text="")
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertEqual(result, "Status code: 500, empty body")

    def test_read_timeout_returns_string_without_attributeerror(self):
        exc = httpx.ReadTimeout("The read operation timed out")
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertIn("timed out", result)

    def test_connect_error_returns_string(self):
        exc = httpx.ConnectError("Connection refused")
        result = accounts_service_accounts.extract_error_details_from_httpx_error(exc)
        self.assertIn("Connection refused", result)


class CreateCourseAccountTaskErrorHandlingTest(test.APITestCase):
    """Test that create_course_account_task stores meaningful error messages on failure."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer,
            kind=ProjectKind.COURSE,
            end_date=datetime.date.today() + datetime.timedelta(days=30),
        )
        self.course_account = factories.CourseAccountFactory(
            project=self.course_project,
            state=CourseAccountState.PENDING,
        )

    def _run_task(self):
        accounts_tasks.create_course_account_task(self.course_account.uuid.hex, "owner")
        self.course_account.refresh_from_db()

    def _make_status_error(self, status_code, *, json_body=None, text=""):
        request = httpx.Request("POST", COURSE_ACCOUNT_URL)
        if json_body is not None:
            response = httpx.Response(status_code, json=json_body, request=request)
        else:
            response = httpx.Response(status_code, text=text, request=request)
        return httpx.HTTPStatusError(
            f"Server error '{status_code}'", request=request, response=response
        )

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.create_course_account"
    )
    def test_http_500_with_json_body_stores_detail_in_error_message(self, mock_create):
        mock_create.side_effect = self._make_status_error(
            500, json_body={"detail": "Internal server error: DB connection failed"}
        )
        self._run_task()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertIn("DB connection failed", self.course_account.error_message)

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.create_course_account"
    )
    def test_http_500_with_non_json_body_stores_raw_text_instead_of_crashing(
        self, mock_create
    ):
        mock_create.side_effect = self._make_status_error(
            500, text="<html>Internal Server Error</html>"
        )
        self._run_task()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertEqual(
            self.course_account.error_message,
            "Status code: 500, message: <html>Internal Server Error</html>",
        )

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.create_course_account"
    )
    def test_http_500_with_empty_body_stores_status_string(self, mock_create):
        mock_create.side_effect = self._make_status_error(500, text="")
        self._run_task()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertEqual(
            self.course_account.error_message, "Status code: 500, empty body"
        )

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.create_course_account"
    )
    def test_read_timeout_stores_timeout_message(self, mock_create):
        mock_create.side_effect = httpx.ReadTimeout("The read operation timed out")
        self._run_task()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertIn("timed out", self.course_account.error_message)

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.create_course_account"
    )
    def test_connect_error_stores_connection_message(self, mock_create):
        mock_create.side_effect = httpx.ConnectError("Connection refused")
        self._run_task()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertIn("Connection refused", self.course_account.error_message)


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=True,
    COURSE_ACCOUNT_URL=COURSE_ACCOUNT_URL,
    COURSE_ACCOUNT_TOKEN_URL=COURSE_ACCOUNT_TOKEN_URL,
    COURSE_ACCOUNT_TOKEN_CLIENT_ID="test-client-id",
    COURSE_ACCOUNT_TOKEN_SECRET="test-client-secret",
    # Not the default, so the assertions prove the setting is what is read.
    USER_MANAGEMENT_API_TIMEOUT=17,
)
class AccountApiRequestTimeoutTest(test.APITestCase):
    """Test that USER_MANAGEMENT_API_TIMEOUT actually reaches the httpx calls."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer, kind=ProjectKind.COURSE
        )
        self.user = structure_factories.UserFactory(username="timeout-check-user")
        self.course_account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.user,
            state=CourseAccountState.OK,
        )

    @patch("httpx.put")
    @patch("httpx.get")
    @patch("httpx.post")
    def test_close_course_account_passes_explicit_timeout(
        self, mock_post, mock_get, mock_put
    ):
        mock_post.return_value = httpx.Response(
            200,
            json={"access_token": "token"},
            request=httpx.Request("POST", COURSE_ACCOUNT_TOKEN_URL),
        )
        mock_get.return_value = httpx.Response(
            200,
            json={"tempAccounts": [{"username": self.user.username}]},
            request=httpx.Request("GET", COURSE_ACCOUNT_URL),
        )
        mock_put.return_value = httpx.Response(
            200, json={}, request=httpx.Request("PUT", COURSE_ACCOUNT_URL)
        )

        accounts_service_accounts.close_course_account(self.course_account)

        self.assertEqual(mock_post.call_args.kwargs["timeout"], 17)
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 17)
        self.assertEqual(mock_put.call_args.kwargs["timeout"], 17)

    @patch("httpx.put")
    @patch("httpx.get")
    def test_close_course_account_by_username_passes_explicit_timeout(
        self, mock_get, mock_put
    ):
        # The account is looked up first, so an account closed already isn't
        # sent another close; an active one is.
        mock_get.return_value = httpx.Response(
            200,
            json={"tempAccount": {"username": self.user.username, "status": "active"}},
            request=httpx.Request("GET", COURSE_ACCOUNT_URL),
        )
        mock_put.return_value = httpx.Response(
            200, json={}, request=httpx.Request("PUT", COURSE_ACCOUNT_URL)
        )
        accounts_service_accounts.close_course_account_by_username(
            self.user.username, "token"
        )
        self.assertEqual(mock_get.call_args.kwargs["timeout"], 17)
        self.assertEqual(mock_put.call_args.kwargs["timeout"], 17)


@override_waldur_core_settings(
    COURSE_ACCOUNT_USE_API=True,
    COURSE_ACCOUNT_URL=COURSE_ACCOUNT_URL,
    COURSE_ACCOUNT_TOKEN_URL=COURSE_ACCOUNT_TOKEN_URL,
    COURSE_ACCOUNT_TOKEN_CLIENT_ID="test-client-id",
    COURSE_ACCOUNT_TOKEN_SECRET="test-client-secret",
)
class CloseCourseAccountTaskErrorHandlingTest(test.APITestCase):
    """Test that close_course_account_task never leaves an account stuck in
    PENDING, which destroy/retry can't recover from (both require OK/ERRED
    as their source state)."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.course_project = structure_factories.ProjectFactory(
            customer=self.fixture.project.customer, kind=ProjectKind.COURSE
        )
        self.user = structure_factories.UserFactory(username="pending-user")
        self.course_account = factories.CourseAccountFactory(
            project=self.course_project,
            user=self.user,
            state=CourseAccountState.PENDING,
        )

    @patch(
        "waldur_mastermind.marketplace.accounts.service_accounts.close_course_account"
    )
    def test_non_httpx_exception_still_marks_account_erred(self, mock_close):
        # e.g. ValidationError("URL for course accounts is not configured"),
        # which close_course_account's own except clause does not catch.
        mock_close.side_effect = ValidationError(
            "URL for course accounts is not configured"
        )

        accounts_tasks.close_course_account_task(self.course_account.uuid.hex)

        self.course_account.refresh_from_db()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertIn("not configured", self.course_account.error_message)

    @respx.mock
    def test_httpx_error_keeps_close_course_account_own_error_message(self):
        # close_course_account marks ERRED itself for httpx errors, with a
        # detailed message; the task's own broader guard must not clobber
        # it with a generic one (it only acts when state is still PENDING).
        respx.post(COURSE_ACCOUNT_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "token"})
        )
        respx.get(COURSE_ACCOUNT_URL + f"/{self.user.username}").mock(
            return_value=httpx.Response(
                200, json={"tempAccounts": [{"username": self.user.username}]}
            )
        )
        respx.put(COURSE_ACCOUNT_URL + f"/{self.user.username}/close").mock(
            return_value=httpx.Response(500, json={"detail": "backend is down"})
        )

        accounts_tasks.close_course_account_task(self.course_account.uuid.hex)

        self.course_account.refresh_from_db()
        self.assertEqual(self.course_account.state, CourseAccountState.ERRED)
        self.assertIn("backend is down", self.course_account.error_message)
