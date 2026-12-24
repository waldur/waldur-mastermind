"""The request serializer named in the API schema is the one that runs (#1910)."""

from uuid import uuid4

from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.support.backend.zammad_utils import Issue
from waldur_mastermind.support.models import TemplateAttachment
from waldur_mastermind.support.tests import factories, zammad_base


class RenderCannedResponseTest(test.APITestCase):
    def setUp(self):
        self.canned_response = factories.CannedResponseFactory(text="Dear {{ name }}!")
        self.provider_response = factories.ProviderCannedResponseFactory(
            text="Dear {{ name }}!", usage_count=0
        )
        self.urls = (
            factories.CannedResponseFactory.get_url(
                self.canned_response, action="render"
            ),
            factories.ProviderCannedResponseFactory.get_url(
                self.provider_response, action="render"
            ),
        )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def test_declared_serializer_refuses_a_context_that_is_not_an_object(self):
        for url in self.urls:
            for context in ("text", 5, None, ["name"]):
                with self.subTest(url=url, context=context):
                    response = self.client.post(url, {"context": context})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("context", response.data)

        self.provider_response.refresh_from_db()
        self.assertEqual(self.provider_response.usage_count, 0)

    def test_declared_serializer_passes_the_context_on(self):
        for url in self.urls:
            for body, expected in (
                ({"context": {"name": "Alice"}}, "Dear Alice!"),
                ({"context": {"name": None}}, "Dear None!"),
                ({"context": {}}, "Dear !"),
                ({}, "Dear !"),
            ):
                with self.subTest(url=url, body=body):
                    response = self.client.post(url, body)

                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual(response.data["rendered_text"], expected)


class DeleteTemplateAttachmentsTest(test.APITestCase):
    def setUp(self):
        self.template = factories.TemplateFactory()
        self.attachment = TemplateAttachment.objects.create(
            template=self.template, file=factories.AttachmentFactory().file
        )
        self.url = factories.TemplateFactory.get_url(
            self.template, "delete_attachments"
        )

    def is_kept(self):
        return TemplateAttachment.objects.filter(pk=self.attachment.pk).exists()

    def test_declared_serializer_checks_the_attachments(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for body in (
            {},
            *(
                {"attachment_ids": value}
                for value in (5, None, "abc", self.attachment.uuid.hex, ["abc"], {})
            ),
        ):
            with self.subTest(body=body):
                response = self.client.post(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("attachment_ids", response.data)
        self.assertTrue(self.is_kept())

    def test_declared_serializer_skips_an_unknown_attachment(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for attachment_ids in ([], [uuid4().hex]):
            with self.subTest(attachment_ids=attachment_ids):
                response = self.client.post(
                    self.url, {"attachment_ids": attachment_ids}
                )

                self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(self.is_kept())

    def test_declared_serializer_does_not_come_before_the_permission(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.post(self.url, {"attachment_ids": 5})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ZammadWebHookTest(zammad_base.BaseTest):
    url = "/api/support-zammad-webhook/"

    def setUp(self):
        super().setUp()
        self.issue = factories.IssueFactory(backend_id=1)
        self.mock_zammad().get_issue.return_value = Issue("1", "open", "test_issue")

    def send(self, body, secret=zammad_base.ZAMMAD_WEBHOOK_TEST_SECRET):
        return self.client.post(self.url, body, HTTP_X_WEBHOOK_SECRET=secret)

    def test_declared_serializer_refuses_a_ticket_without_an_id(self):
        for body in (
            {},
            *({"ticket": value} for value in ([], None, "1", 1, {})),
            *({"ticket": {"id": value}} for value in (None, "", [], [1], {"a": 1})),
        ):
            with self.subTest(body=body):
                response = self.send(body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("ticket", response.data)
        self.mock_zammad().get_issue.assert_not_called()

    def test_declared_serializer_ignores_the_rest_of_the_payload(self):
        # Zammad sends the number of the ticket together with all its data.
        response = self.send(
            {
                "ticket": {"id": 1, "title": "test_issue", "state": {"name": "open"}},
                "article": {"id": 2, "attachments": []},
            }
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.mock_zammad().get_issue.assert_called_once()

    def test_declared_serializer_keeps_404_for_an_unknown_ticket(self):
        response = self.send({"ticket": {"id": 404}})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_declared_serializer_does_not_come_before_the_shared_secret(self):
        response = self.send({"ticket": []}, secret="wrong")  # noqa: S106

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
