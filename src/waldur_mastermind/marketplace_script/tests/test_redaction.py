import base64
import json
from unittest import mock

from docker.errors import ContainerError
from rest_framework import test

from waldur_kubernetes.exceptions import KubernetesException
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_script.exceptions import JobFailedException
from waldur_mastermind.marketplace_script.tasks import (
    pull_resource,
    resource_options_have_been_changed,
)

from . import fixtures

TOKEN = "waldur-token-1234567890abcdef"
QUOTED = "pass\\word-with-backslash"
PREFIX = "tenant-prod"


def encoded(data):
    return base64.b64encode(json.dumps(data).encode()).decode()


class RedactionTestBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ScriptFixture()
        self.offering = self.fixture.offering
        self.offering.secret_options = {
            "language": "python",
            "create": "print('x')",
            "pull": "print('x')",
            "resource_options_handler": "print('x')",
            "environ": [
                {"name": "WALDUR_API_TOKEN", "value": TOKEN},
                {"name": "PASSWORD", "value": QUOTED},
                {"name": "PREFIX", "value": PREFIX},
                {"name": "CONFIG", "value": {"key": "secret-in-a-dict"}},
                {"name": "SHORT", "value": "abc"},
            ],
        }
        self.offering.save()

    def make_order(self):
        return marketplace_factories.OrderFactory(
            project=self.fixture.project,
            created_by=self.fixture.owner,
            offering=self.offering,
            attributes={"name": "name"},
            state=OrderStates.EXECUTING,
        )

    def process(self):
        order = self.make_order()
        orders_utils.process_order(order, self.fixture.staff)
        order.refresh_from_db()
        return order

    def assert_no_secret(self, *texts):
        for text in texts:
            for secret in (TOKEN, QUOTED, "secret-in-a-dict"):
                self.assertNotIn(secret, json.dumps(text or ""))


@mock.patch("waldur_mastermind.marketplace_script.utils.execute_script")
class OrderOutputRedactionTest(RedactionTestBase):
    def test_environ_values_are_redacted_from_order_output(self, execute_script):
        execute_script.return_value = f"debug {TOKEN} abc\nbackend-id\n"
        order = self.process()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.output, "debug [redacted] abc\nbackend-id\n")

    def test_json_form_of_a_dict_value_is_redacted(self, execute_script):
        execute_script.return_value = 'config {"key": "secret-in-a-dict"}\nbackend-id\n'
        order = self.process()
        self.assertIn("[redacted]", order.output)
        self.assert_no_secret(order.output)

    def test_backend_id_is_parsed_from_the_output_as_printed(self, execute_script):
        execute_script.return_value = f"{PREFIX}-42\n"
        order = self.process()
        self.assertEqual(order.resource.backend_id, f"{PREFIX}-42")

    def test_secrets_are_redacted_from_decoded_metadata(self, execute_script):
        metadata = {
            "backend_metadata": {"token": TOKEN, "cpu": 1},
            "endpoints": [{"name": "api", "url": "https://api.example.com/"}],
        }
        execute_script.return_value = f"backend-id {encoded(metadata)}\n"
        order = self.process()
        order.resource.refresh_from_db()
        self.assertEqual(
            order.resource.backend_metadata, {"token": "[redacted]", "cpu": 1}
        )
        stored = json.loads(base64.b64decode(order.output.split()[-1]))
        self.assertEqual(stored["backend_metadata"], {"token": "[redacted]", "cpu": 1})
        self.assert_no_secret(order.output)

    def test_failed_container_error_is_redacted(self, execute_script):
        execute_script.side_effect = ContainerError(
            mock.Mock(),
            1,
            ["python", "script"],
            "python:3.12-alpine",
            # docker-py passes bytes for stderr at runtime; types-docker stubs type it as str | None.
            f"auth failed for {TOKEN} and {QUOTED}\n".encode(),  # ty: ignore[invalid-argument-type]
        )
        order = self.process()
        self.assertEqual(order.state, OrderStates.ERRED)
        self.assertIn("[redacted]", order.error_message)
        self.assert_no_secret(order.output, order.error_message, order.error_traceback)

    def test_failed_kubernetes_job_is_redacted(self, execute_script):
        execute_script.side_effect = JobFailedException(f"pod log: {TOKEN}")
        order = self.process()
        self.assertEqual(order.state, OrderStates.ERRED)
        self.assertIn("[redacted]", order.error_message)
        self.assert_no_secret(order.output, order.error_message, order.error_traceback)

    def test_kubernetes_api_error_is_redacted(self, execute_script):
        execute_script.side_effect = KubernetesException(f"spec env: {TOKEN}")
        order = self.process()
        self.assertEqual(order.state, OrderStates.ERRED)
        self.assertIn("[redacted]", order.error_message)
        self.assert_no_secret(order.error_message, order.error_traceback)


@mock.patch("waldur_mastermind.marketplace_script.utils.execute_script")
class ResourceTaskRedactionTest(RedactionTestBase):
    def setUp(self):
        super().setUp()
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()

    def test_failed_pull_is_redacted(self, execute_script):
        execute_script.side_effect = Exception(f"pull failed: {TOKEN}")
        pull_resource(self.resource.id)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.ERRED)
        self.assertEqual(self.resource.error_message, "pull failed: [redacted]")
        self.assert_no_secret(self.resource.error_traceback)

    def test_pull_report_is_redacted(self, execute_script):
        execute_script.return_value = encoded(
            {"report": [{"header": "Access", "body": f"token {TOKEN}"}]}
        )
        pull_resource(self.resource.id)
        self.resource.refresh_from_db()
        self.assertEqual(
            self.resource.report, [{"header": "Access", "body": "token [redacted]"}]
        )

    def test_failed_options_handler_is_redacted(self, execute_script):
        execute_script.side_effect = Exception(f"handler failed: {TOKEN}")
        resource_options_have_been_changed(self.resource.id, None)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.error_message, "handler failed: [redacted]")
        self.assert_no_secret(self.resource.error_traceback)
