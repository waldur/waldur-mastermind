"""A body that is valid JSON but not an object is refused with 400 (#1891)."""

from django.urls import reverse
from rest_framework import status, test

from waldur_core.core.tests.helpers import NonObjectBodyMixin
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.support.tests import factories


class NonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def test_staff_endpoints(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for url in (
            factories.CannedResponseFactory.get_url(action="render"),
            factories.ProviderCannedResponseFactory.get_url(action="render"),
            factories.TemplateFactory.get_url(action="delete_attachments"),
        ):
            self.assert_non_object_body_refused(url)

    def test_operator_webhooks_without_a_shared_secret(self):
        for url in ("/api/support-zammad-webhook/", "/api/support-smax-webhook/"):
            self.assert_non_object_body_refused(url)

    def test_provider_webhook(self):
        helpdesk = factories.ProviderHelpdeskFactory(webhook_secret="secret")
        url = reverse(
            "provider-webhook",
            kwargs={
                "provider_uuid": helpdesk.uuid.hex,
                "backend_type": helpdesk.backend_type,
            },
        )

        response = self.send_json(url, [])
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        self.client.credentials(HTTP_X_WEBHOOK_SECRET="secret")
        self.assert_non_object_body_refused(url)
