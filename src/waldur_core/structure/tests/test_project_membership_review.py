from datetime import timedelta

from ddt import data, ddt
from django.core import mail
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.core.tests.helpers import enable_notifications
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.factories import RoleFactory
from waldur_core.structure import models, tasks
from waldur_core.structure.tests import factories, fixtures

REMOVES_MEMBERS = PermissionEnum.DELETE_PROJECT_PERMISSION


def make_overdue(review):
    models.ProjectPermissionReview.objects.filter(pk=review.pk).update(
        created=timezone.now() - timedelta(days=31)
    )
    review.refresh_from_db()


class MembershipReviewTestCase(APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.customer = self.fixture.customer
        self.customer.membership_review_enabled = True
        self.customer.save()
        ProjectRole.MANAGER.add_permission(REMOVES_MEMBERS)
        CustomerRole.OWNER.add_permission(REMOVES_MEMBERS)

    def list_assigned(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProjectPermissionReviewFactory.get_list_url(),
            {"assigned_to_me": True},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [item["uuid"] for item in response.data]


@ddt
class ProjectPermissionReviewCloseActionTest(MembershipReviewTestCase):
    def setUp(self):
        super().setUp()
        self.review = factories.ProjectPermissionReviewFactory(project=self.project)
        self.close_url = factories.ProjectPermissionReviewFactory.get_url(
            self.review, action="close"
        )

    @data("staff", "manager", "owner")
    def test_who_may_remove_members_can_close_review(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.post(self.close_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.review.refresh_from_db()
        self.assertFalse(self.review.is_pending)

    @data("user", "admin", "member")
    def test_who_may_not_remove_members_cannot_see_review(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.post(self.close_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.review.refresh_from_db()
        self.assertTrue(self.review.is_pending)

    def test_custom_role_that_may_remove_members_can_close_review(self):
        deputy_role = RoleFactory(content_type=ProjectRole.MANAGER.content_type)
        deputy_role.add_permission(REMOVES_MEMBERS)
        deputy = factories.UserFactory()
        self.project.add_user(deputy, deputy_role)
        self.client.force_authenticate(deputy)
        response = self.client.post(self.close_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_review_permission_alone_no_longer_gives_access(self):
        role = RoleFactory(content_type=ProjectRole.MANAGER.content_type)
        role.add_permission(PermissionEnum.REVIEW_PROJECT_MEMBERSHIP)
        user = factories.UserFactory()
        self.project.add_user(user, role)
        self.client.force_authenticate(user)
        response = self.client.post(self.close_url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_completed_review_records_confirmed_and_removed_members(self):
        manager = self.fixture.manager
        member = self.fixture.member
        leaver = factories.UserFactory()
        self.project.add_user(leaver, ProjectRole.MEMBER)
        self.project.remove_user(leaver)

        self.client.force_authenticate(manager)
        self.client.post(self.close_url)
        # Later changes to the team leave the record alone.
        self.project.remove_user(member)

        response = self.client.get(
            factories.ProjectPermissionReviewFactory.get_url(self.review)
        )
        confirmed = {m["uuid"] for m in response.data["confirmed_members"]}
        removed = {m["uuid"] for m in response.data["removed_members"]}
        self.assertEqual(confirmed, {manager.uuid.hex, member.uuid.hex})
        self.assertEqual(removed, {leaver.uuid.hex})
        self.assertEqual(response.data["reviewer_uuid"], manager.uuid)

    def test_removed_member_deactivated_since_stays_in_the_record(self):
        leaver = factories.UserFactory()
        self.project.add_user(leaver, ProjectRole.MEMBER)
        self.project.remove_user(leaver)
        leaver.is_active = False
        leaver.save()
        self.review.close(self.fixture.staff)
        self.assertEqual(
            [m["uuid"] for m in self.review.removed_members], [leaver.uuid.hex]
        )


class ProjectPermissionReviewAssignmentTest(MembershipReviewTestCase):
    def setUp(self):
        super().setUp()
        self.review = factories.ProjectPermissionReviewFactory(project=self.project)

    def test_team_is_asked_and_organization_is_not_while_not_overdue(self):
        self.assertEqual(
            self.list_assigned(self.fixture.manager), [self.review.uuid.hex]
        )
        self.assertEqual(self.list_assigned(self.fixture.owner), [])

    def test_overdue_review_reaches_organization(self):
        _ = self.fixture.manager
        make_overdue(self.review)
        self.assertEqual(self.list_assigned(self.fixture.owner), [self.review.uuid.hex])

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            factories.ProjectPermissionReviewFactory.get_url(self.review)
        )
        self.assertTrue(response.data["is_overdue"])

    def test_organization_is_asked_at_once_when_nobody_on_team_may_remove(self):
        _ = self.fixture.member
        self.assertEqual(self.list_assigned(self.fixture.owner), [self.review.uuid.hex])

    def test_member_is_not_asked(self):
        self.assertEqual(self.list_assigned(self.fixture.member), [])

    def test_organization_is_asked_when_the_only_team_reviewer_is_deactivated(self):
        manager = self.fixture.manager
        manager.is_active = False
        manager.save()
        self.assertEqual(self.list_assigned(self.fixture.owner), [self.review.uuid.hex])
        self.assertIn(self.fixture.owner, self.review.get_reviewers())

    def test_nobody_is_asked_where_reviews_are_off(self):
        self.customer.membership_review_enabled = False
        self.customer.save()
        self.assertEqual(self.list_assigned(self.fixture.manager), [])


class CreateProjectPermissionReviewsTest(MembershipReviewTestCase):
    def reviews(self):
        return models.ProjectPermissionReview.objects.filter(project=self.project)

    def setUp(self):
        super().setUp()
        _ = self.fixture.manager
        _ = self.fixture.member
        self.customer.membership_review_enabled = False
        self.customer.save()

    def enable_for_organization(self):
        self.customer.membership_review_enabled = True
        self.customer.save()

    def test_no_review_while_switched_off(self):
        tasks.create_project_permission_reviews()
        self.assertFalse(self.reviews().exists())

    def test_organization_switch_creates_review(self):
        self.enable_for_organization()
        tasks.create_project_permission_reviews()
        self.assertTrue(self.reviews().filter(is_pending=True).exists())

    def test_project_switch_creates_review_when_organization_is_off(self):
        self.project.membership_review_enabled = True
        self.project.save()
        tasks.create_project_permission_reviews()
        self.assertTrue(self.reviews().filter(is_pending=True).exists())

    def test_project_switch_wins_over_organization(self):
        self.enable_for_organization()
        self.project.membership_review_enabled = False
        self.project.save()
        tasks.create_project_permission_reviews()
        self.assertFalse(self.reviews().exists())

    def test_review_waiting_where_reviews_are_off_is_dropped(self):
        factories.ProjectPermissionReviewFactory(project=self.project)
        tasks.create_project_permission_reviews()
        self.assertFalse(self.reviews().exists())

    def test_no_new_review_while_one_is_pending(self):
        self.enable_for_organization()
        factories.ProjectPermissionReviewFactory(project=self.project)
        tasks.create_project_permission_reviews()
        self.assertEqual(self.reviews().count(), 1)

    def test_no_new_review_within_90_days_of_the_last(self):
        self.enable_for_organization()
        factories.ProjectPermissionReviewFactory(
            project=self.project,
            is_pending=False,
            closed=timezone.now() - timedelta(days=30),
        )
        tasks.create_project_permission_reviews()
        self.assertEqual(self.reviews().count(), 1)

    def test_new_review_after_90_days(self):
        self.enable_for_organization()
        factories.ProjectPermissionReviewFactory(
            project=self.project,
            is_pending=False,
            closed=timezone.now() - timedelta(days=120),
        )
        tasks.create_project_permission_reviews()
        self.assertTrue(self.reviews().filter(is_pending=True).exists())

    def test_no_review_for_project_without_users(self):
        self.enable_for_organization()
        empty = factories.ProjectFactory(customer=self.customer)
        tasks.create_project_permission_reviews()
        self.assertFalse(
            models.ProjectPermissionReview.objects.filter(project=empty).exists()
        )


class MembershipReviewEmailTest(MembershipReviewTestCase):
    def setUp(self):
        super().setUp()
        self.manager = self.fixture.manager
        self.owner = self.fixture.owner
        enable_notifications(
            "structure.membership_review_due", "structure.membership_review_overdue"
        )

    def enable_emails(self):
        self.customer.membership_review_emails = True
        self.customer.save()

    def recipients(self):
        return sorted(address for message in mail.outbox for address in message.to)

    def test_no_email_while_emails_are_off(self):
        tasks.create_project_permission_reviews()
        self.assertEqual(mail.outbox, [])

    def test_due_email_is_sent_once_to_the_team(self):
        self.enable_emails()
        tasks.create_project_permission_reviews()
        tasks.create_project_permission_reviews()
        self.assertEqual(self.recipients(), [self.manager.email])

    def test_overdue_email_also_reaches_organization_once(self):
        self.enable_emails()
        tasks.create_project_permission_reviews()
        mail.outbox.clear()
        make_overdue(models.ProjectPermissionReview.objects.get(project=self.project))
        tasks.create_project_permission_reviews()
        tasks.create_project_permission_reviews()
        self.assertEqual(
            self.recipients(), sorted([self.manager.email, self.owner.email])
        )

    def test_emails_switched_on_for_an_overdue_review_send_only_the_overdue_one(self):
        tasks.create_project_permission_reviews()
        make_overdue(models.ProjectPermissionReview.objects.get(project=self.project))
        self.enable_emails()
        tasks.create_project_permission_reviews()
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(all("overdue" in m.subject for m in mail.outbox))

    def test_no_email_to_who_turned_notifications_off(self):
        self.enable_emails()
        self.manager.notifications_enabled = False
        self.manager.save()
        tasks.create_project_permission_reviews()
        self.assertEqual(mail.outbox, [])


@ddt
class MembershipReviewSettingsTest(MembershipReviewTestCase):
    def setUp(self):
        super().setUp()
        self.url = factories.CustomerFactory.get_url(
            self.customer, action="membership-review"
        )
        self.values = {
            "membership_review_enabled": False,
            "membership_review_popup": False,
            "membership_review_emails": True,
        }

    def test_defaults(self):
        customer = factories.CustomerFactory()
        self.assertFalse(customer.membership_review_enabled)
        self.assertTrue(customer.membership_review_popup)
        self.assertFalse(customer.membership_review_emails)
        self.assertIsNone(self.project.membership_review_enabled)

    @data("owner", "staff")
    def test_owner_and_staff_switch_reviews(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.post(self.url, self.values)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.membership_review_enabled)
        self.assertFalse(self.customer.membership_review_popup)
        self.assertTrue(self.customer.membership_review_emails)

    @data("manager", "member")
    def test_project_team_cannot_switch_reviews(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.post(self.url, self.values)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.membership_review_enabled)

    def test_project_follows_organization_until_set(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.ProjectFactory.get_url(self.project)
        response = self.client.get(url)
        self.assertIsNone(response.data["membership_review_enabled"])
        self.assertTrue(response.data["customer_membership_review_enabled"])

        response = self.client.patch(url, {"membership_review_enabled": False})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.project.refresh_from_db()
        self.assertFalse(self.project.membership_review_enabled)


class CustomerPermissionReviewRecordTest(MembershipReviewTestCase):
    def test_organization_review_records_who_left_one_of_its_projects(self):
        review = models.CustomerPermissionReview.objects.create(customer=self.customer)
        leaver = factories.UserFactory()
        self.project.add_user(leaver, ProjectRole.MEMBER)
        self.project.remove_user(leaver)
        review.close(self.fixture.staff)
        self.assertEqual([m["uuid"] for m in review.removed_members], [leaver.uuid.hex])
