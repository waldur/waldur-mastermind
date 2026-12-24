from typing import Any, cast
from unittest import mock

from django.db import IntegrityError
from rest_framework import status

from waldur_core.core import utils as core_utils
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import NotificationTemplate
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.support import models, tasks
from waldur_mastermind.support.backend import SupportBackendType
from waldur_mastermind.support.backend.smax import SmaxServiceBackend
from waldur_mastermind.support.backend.smax_utils import Comment, Issue, User
from waldur_mastermind.support.tests import factories, fixtures, smax_base
from waldur_mastermind.support.utils import get_issue_thread_headers


def _set_notification_template(path, content):
    # update_or_create rather than a bare .create(): path is now unique, and
    # this notification path is real (part of the registered NOTIFICATIONS),
    # so another test setting it up first must not fail this one.
    NotificationTemplate.objects.update_or_create(
        path=path, defaults={"name": path, "content": content}
    )


class CommentCreateTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.support_user = factories.SupportUserFactory(
            user=self.fixture.staff, backend_name=self.fixture.backend_name
        )
        self.url = factories.IssueFactory.get_url(self.fixture.issue, "comment")

        self.smax_comment = Comment(
            description="comment text",
            backend_user_id=cast(Any, self.support_user.backend_id),
            is_public=True,
            id="abc123",
        )
        self.mock_smax().add_comment.return_value = self.smax_comment

    def _get_valid_payload(self, **additional):
        payload = {
            "description": "comment text",
        }
        payload.update(additional)
        return payload

    def test_create_comment(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        response = self.client.post(self.url, data=self._get_valid_payload())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.mock_smax().add_comment.assert_called_once()
        comment = models.Comment.objects.get(uuid=response.data["uuid"])
        self.assertEqual(str(comment.backend_id), str(self.smax_comment.id))

    def test_create_comment_if_issue_is_resolved(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        self.fixture.issue.set_resolved()

        response = self.client.post(self.url, data=self._get_valid_payload())

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_comment_recorded_by_a_concurrent_sync_is_kept_once(self):
        # SMAX announces the new comment by webhook while it is still being
        # pushed, and the sync prompted by it records the comment first.
        def add_comment_and_sync(issue_backend_id, smax_comment):
            models.Comment.objects.create(
                issue=self.fixture.issue,
                author=self.support_user,
                description="comment text",
                backend_name=SupportBackendType.SMAX,
                backend_id=self.smax_comment.id,
                state=CoreStates.OK,
            )
            return self.smax_comment

        self.mock_smax().add_comment.side_effect = add_comment_and_sync
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(self.url, data=self._get_valid_payload())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        comments = models.Comment.objects.filter(
            backend_name=SupportBackendType.SMAX, backend_id=self.smax_comment.id
        )
        self.assertEqual(comments.count(), 1)
        self.assertEqual(comments.get().uuid.hex, response.data["uuid"])
        self.assertEqual(comments.get().state, CoreStates.OK)

    def test_comment_id_recorded_on_another_issue_is_not_taken_over(self):
        other_comment = factories.CommentFactory(
            issue=factories.IssueFactory(),
            backend_name=SupportBackendType.SMAX,
            backend_id=self.smax_comment.id,
            description="another ticket's comment",
        )
        comment = factories.CommentFactory(
            issue=self.fixture.issue,
            author=self.support_user,
            backend_name=SupportBackendType.SMAX,
            backend_id=None,
        )

        with self.assertRaises(IntegrityError):
            SmaxServiceBackend().create_comment(comment)

        other_comment.refresh_from_db()
        self.assertEqual(other_comment.description, "another ticket's comment")
        self.assertEqual(other_comment.backend_id, self.smax_comment.id)


class CommentUpdateTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.fixture.comment.state = CoreStates.OK
        self.fixture.comment.save()
        self.support_user = factories.SupportUserFactory(
            user=self.fixture.staff, backend_name=self.fixture.backend_name
        )
        self.url = factories.CommentFactory.get_url(self.fixture.comment)

    def _get_valid_payload(self, **additional):
        payload = {
            "description": "new comment text",
        }
        payload.update(additional)
        return payload

    def test_update_issue(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        response = self.client.patch(self.url, data=self._get_valid_payload())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.mock_smax().update_comment.assert_called_once()


class CommentDeleteTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.fixture.comment.state = CoreStates.OK
        self.fixture.comment.save()
        self.url = factories.CommentFactory.get_url(self.fixture.comment)

    def test_update_issue(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.mock_smax().delete_comment.assert_called_once()


class SyncFromSmaxTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.issue = self.fixture.issue
        self.comment = self.fixture.comment
        self.smax_comment = Comment(
            description="new description",
            backend_user_id=self.comment.author,
            is_public=False,
            id=self.comment.backend_id,
        )
        self.smax_issue = Issue(
            cast(Any, 1),
            "test",
            "description",
            "RequestStatusReady",
            comments=[self.smax_comment],
        )
        self.mock_smax().get_issue.return_value = self.smax_issue
        self.backend = SmaxServiceBackend()

    def test_sync_comment(self):
        self.backend.sync_issues()
        self.comment.refresh_from_db()
        self.assertEqual(self.comment.description, self.smax_comment.description)
        self.assertEqual(self.comment.is_public, self.smax_comment.is_public)


class SyncConcurrentCommentTest(smax_base.BaseTest):
    """A comment SMAX reports may be recorded by another writer (a concurrent
    sync of the same ticket, or the push of a Waldur comment) between the
    sync's existence check and its insert."""

    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.issue = self.fixture.issue
        self.issue.backend_name = SupportBackendType.SMAX
        self.issue.save()
        self.other_writer_author = factories.SupportUserFactory(
            backend_name=SupportBackendType.SMAX
        )
        self.smax_comment = Comment(
            description="text from SMAX",
            backend_user_id="smax-user-1",
            is_public=False,
            id="smax-comment-1",
        )
        self.mock_smax().get_issue.return_value = Issue(
            "test",
            "description",
            self.issue.backend_id,
            "RequestStatusReady",
            comments=[self.smax_comment],
        )
        self.mock_smax().get_user.side_effect = self._record_comment_and_get_user
        self.backend = SmaxServiceBackend()

    def _record_comment_and_get_user(self, backend_user_id):
        models.Comment.objects.create(
            issue=self.issue,
            author=self.other_writer_author,
            description="text recorded by the other writer",
            is_public=True,
            backend_name=SupportBackendType.SMAX,
            backend_id=self.smax_comment.id,
            state=CoreStates.OK,
        )
        return User("smax@example.com", "SMAX user", id=backend_user_id)

    def _synced_comments(self):
        return models.Comment.objects.filter(
            backend_name=SupportBackendType.SMAX, backend_id=self.smax_comment.id
        )

    def test_sync_updates_the_comment_another_writer_recorded(self):
        self.backend.sync_single_issue(self.issue)

        self.assertEqual(self._synced_comments().count(), 1)
        comment = self._synced_comments().get()
        self.assertEqual(comment.author, self.other_writer_author)
        self.assertEqual(comment.description, self.smax_comment.description)
        self.assertEqual(comment.is_public, self.smax_comment.is_public)

    def test_web_hook_succeeds_when_another_writer_recorded_the_comment(self):
        response = self.client.post(
            "/api/support-smax-webhook/",
            data={"id": self.issue.backend_id},
            HTTP_X_WEBHOOK_SECRET=smax_base.SMAX_WEBHOOK_TEST_SECRET,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._synced_comments().count(), 1)

    def test_sync_leaves_a_comment_recorded_on_another_issue_alone(self):
        other_issue = factories.IssueFactory()

        def record_on_other_issue_and_get_user(backend_user_id):
            models.Comment.objects.create(
                issue=other_issue,
                author=self.other_writer_author,
                description="another ticket's comment",
                backend_name=SupportBackendType.SMAX,
                backend_id=self.smax_comment.id,
            )
            return User("smax@example.com", "SMAX user", id=backend_user_id)

        self.mock_smax().get_user.side_effect = record_on_other_issue_and_get_user

        self.backend.sync_single_issue(self.issue)

        comment = self._synced_comments().get()
        self.assertEqual(comment.issue, other_issue)
        self.assertEqual(comment.description, "another ticket's comment")

    def test_update_of_a_comment_deleted_meanwhile_is_skipped(self):
        comment = models.Comment.objects.create(
            issue=self.issue,
            author=self.other_writer_author,
            description="old",
            backend_name=SupportBackendType.SMAX,
            backend_id=self.smax_comment.id,
            state=CoreStates.OK,
        )
        models.Comment.objects.filter(pk=comment.pk).delete()

        self.backend._update_comment_from_smax(comment, self.smax_comment)

        self.assertFalse(self._synced_comments().exists())


class ConfirmationCommentTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.issue = self.fixture.issue
        self.backend = SmaxServiceBackend()

    def test_create_confirmation_comment_if_template_exists(self):
        factories.TemplateConfirmationCommentFactory(template="template")
        self.backend.create_confirmation_comment(self.issue)
        self.mock_smax().add_comment.assert_called_once()

    def test_not_create_confirmation_comment_if_template_does_not_exist(self):
        self.backend.create_confirmation_comment(self.issue)
        self.mock_smax().add_comment.assert_not_called()


@mock.patch("waldur_mastermind.support.tasks.core_utils.send_mail")
class CommentNotificationTest(smax_base.BaseTest):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.comment = self.fixture.comment
        self.comment.description = "<p>message</p>"
        self.comment.save()

    def test_add_comment_notification(self, mock_send_mail):
        structure_factories.NotificationFactory(
            key="support.notification_comment_added", enabled=True
        )
        _set_notification_template(
            "support/notification_comment_added_message.html", "{{ description|safe }}"
        )
        _set_notification_template(
            "support/notification_comment_added_message.txt", "{{ description }}"
        )
        _set_notification_template(
            "support/notification_comment_added_subject.txt", "New comment."
        )
        serialized_comment = core_utils.serialize_instance(self.comment)
        tasks.send_comment_added_notification(serialized_comment)
        mock_send_mail.assert_called_once_with(
            f"[{self.fixture.issue.key}] New comment.",
            "message",
            [self.fixture.issue.caller.email],
            html_message="<p>message</p>",
            headers=get_issue_thread_headers(self.fixture.issue.uuid),
        )

    def test_update_comment_notification(self, mock_send_mail):
        structure_factories.NotificationFactory(
            key="support.notification_comment_updated", enabled=True
        )
        _set_notification_template(
            "support/notification_comment_updated_message.html",
            "New: {{ description|safe }}, old: {{ old_description|safe }}",
        )
        _set_notification_template(
            "support/notification_comment_updated_message.txt",
            "New: {{ description }}, old: {{ old_description|safe }}",
        )
        _set_notification_template(
            "support/notification_comment_updated_subject.txt", "Update comment."
        )
        serialized_comment = core_utils.serialize_instance(self.comment)
        old_description = "<p>old message</p>"
        tasks.send_comment_updated_notification(serialized_comment, old_description)
        mock_send_mail.assert_called_once_with(
            f"[{self.fixture.issue.key}] Update comment.",
            "New: message, old: old message",
            [self.fixture.issue.caller.email],
            html_message="New: <p>message</p>, old: <p>old message</p>",
            headers=get_issue_thread_headers(self.fixture.issue.uuid),
        )

    def test_notifications_for_a_comment_deleted_meanwhile_are_dropped(
        self, mock_send_mail
    ):
        # A copy recorded by a sync that lost a race is deleted before its
        # notification task runs.
        serialized_comment = core_utils.serialize_instance(self.comment)
        self.comment.delete()

        tasks.send_comment_added_notification(serialized_comment)
        tasks.send_comment_updated_notification(serialized_comment, "old")

        mock_send_mail.assert_not_called()
