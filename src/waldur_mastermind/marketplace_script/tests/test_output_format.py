import base64
from unittest import mock

from rest_framework import test

from waldur_core.core.tests.helpers import present
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_script.tasks import pull_resource

from . import fixtures


class CreateOutputTestBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ScriptFixture()
        self.fixture.offering.secret_options = {
            "language": "python",
            "create": 'print("test creation")',
        }
        self.fixture.offering.save()
        self.order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            created_by=self.fixture.owner,
            offering=self.fixture.offering,
            attributes={
                "name": "name",
            },
            limits={"cpu": 10},
            state=OrderStates.EXECUTING,
        )


@mock.patch("waldur_mastermind.marketplace_script.utils.docker")
@mock.patch("waldur_mastermind.marketplace_script.utils.check_docker_socket_access")
class CreateOutputFormatTest(CreateOutputTestBase):
    def test_output_is_blank(self, mock_check_access, mock_docker):
        fixtures.mock_docker_run(mock_docker, b"")
        orders_utils.process_order(self.order, self.fixture.staff)
        self.assertEqual(self.order.resource.state, ResourceStates.OK)
        self.assertEqual(self.order.resource.backend_id, "")
        self.assertEqual(self.order.resource.backend_metadata, {})
        self.assertFalse(
            marketplace_models.ResourceAccessEndpoint.objects.filter(
                resource=self.order.resource
            ).exists()
        )

    def test_output_includes_only_backend_id(self, mock_check_access, mock_docker):
        fixtures.mock_docker_run(mock_docker, (b"Some lines\n" + b"backend_id"))
        orders_utils.process_order(self.order, self.fixture.staff)
        self.assertEqual(self.order.resource.state, ResourceStates.OK)
        self.assertEqual(self.order.resource.backend_id, "backend_id")
        self.assertEqual(self.order.resource.backend_metadata, {})
        self.assertFalse(
            marketplace_models.ResourceAccessEndpoint.objects.filter(
                resource=self.order.resource
            ).exists()
        )

    def test_output_includes_backend_id_and_metadata(
        self, mock_check_access, mock_docker
    ):
        fixtures.mock_docker_run(
            mock_docker,
            (
                b"Some lines\n"
                + b"backend_id"
                + b" "
                + base64.b64encode(b'{"backend_metadata": {"cpu": 1}}')
            ),
        )
        orders_utils.process_order(self.order, self.fixture.staff)
        self.assertEqual(self.order.resource.state, ResourceStates.OK)
        self.assertEqual(self.order.resource.backend_id, "backend_id")
        self.assertEqual(self.order.resource.backend_metadata, {"cpu": 1})
        self.assertFalse(
            marketplace_models.ResourceAccessEndpoint.objects.filter(
                resource=self.order.resource
            ).exists()
        )

    def test_output_includes_backend_id_metadata_and_endpoints(
        self, mock_check_access, mock_docker
    ):
        fixtures.mock_docker_run(
            mock_docker,
            (
                b"Some lines\n"
                + b"backend_id"
                + b" "
                + base64.b64encode(
                    b"""{
                    "backend_metadata": {"cpu": 1},
                    "endpoints": [
                        {
                            "name": "start",
                            "url": "https://start.example.com/"
                        }
                    ]
                }"""
                )
            ),
        )
        orders_utils.process_order(self.order, self.fixture.staff)
        self.assertEqual(self.order.resource.state, ResourceStates.OK)
        self.assertEqual(self.order.resource.backend_id, "backend_id")
        self.assertEqual(self.order.resource.backend_metadata, {"cpu": 1})
        self.assertTrue(
            marketplace_models.ResourceAccessEndpoint.objects.filter(
                resource=self.order.resource
            ).exists()
        )

    def test_endpoints_outside_the_allowed_domains_are_dropped(
        self, mock_check_access, mock_docker
    ):
        marketplace_factories.ServiceProviderFactory(
            customer=self.fixture.offering.customer,
            allowed_domains=["provider.example"],
        )
        fixtures.mock_docker_run(
            mock_docker,
            (
                b"backend_id "
                + base64.b64encode(
                    b"""{"endpoints": [
                    {"name": "api", "url": "https://api.provider.example/v1"},
                    {"name": "elsewhere", "url": "https://attacker.example/v1"}
                ]}"""
                )
            ),
        )
        orders_utils.process_order(self.order, self.fixture.staff)
        self.order.refresh_from_db()
        self.assertEqual(self.order.resource.state, ResourceStates.OK)
        self.assertEqual(
            list(
                marketplace_models.ResourceAccessEndpoint.objects.filter(
                    resource=self.order.resource
                ).values_list("url", flat=True)
            ),
            ["https://api.provider.example/v1"],
        )


@mock.patch("waldur_mastermind.marketplace_script.utils.execute_script")
class CreateOutputEndpointValidationTest(CreateOutputTestBase):
    def test_endpoints_that_are_not_valid_backend_urls_are_dropped(
        self, execute_script
    ):
        marketplace_factories.ServiceProviderFactory(
            customer=self.fixture.offering.customer,
            allowed_domains=["provider.example"],
        )
        execute_script.return_value = (
            "backend_id "
            + base64.b64encode(
                b"""{"endpoints": [
                    {"name": "api", "url": "https://api.provider.example/v1"},
                    {"name": "js", "url": "javascript://api.provider.example/%0aalert(1)"},
                    {"name": "slash", "url": "https://attacker.example\\\\@api.provider.example/"},
                    {"name": "relative", "url": "/"}
                ]}"""
            ).decode()
        )
        orders_utils.process_order(self.order, self.fixture.staff)
        self.order.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.DONE)
        self.assertEqual(
            list(
                marketplace_models.ResourceAccessEndpoint.objects.filter(
                    resource=self.order.resource
                ).values_list("name", flat=True)
            ),
            ["api"],
        )

    def test_invalid_endpoints_are_dropped_without_allowed_domains(
        self, execute_script
    ):
        execute_script.return_value = (
            "backend_id "
            + base64.b64encode(
                b"""{"endpoints": [
                    {"name": "api", "url": "https://api.example.com/v1"},
                    {"name": "js", "url": "javascript:alert(1)"}
                ]}"""
            ).decode()
        )
        orders_utils.process_order(self.order, self.fixture.staff)
        self.assertEqual(
            list(
                marketplace_models.ResourceAccessEndpoint.objects.filter(
                    resource=self.order.resource
                ).values_list("name", flat=True)
            ),
            ["api"],
        )


@mock.patch("waldur_mastermind.marketplace_script.utils.docker")
@mock.patch("waldur_mastermind.marketplace_script.utils.check_docker_socket_access")
class PullOutputFormatTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.ScriptFixture()
        self.offering = self.fixture.offering
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.component = self.offering.components.first()
        self.component.billing_type = BillingTypes.USAGE
        self.component.save()

    def test_output_is_blank(self, mock_check_access, mock_docker):
        fixtures.mock_docker_run(mock_docker, b"")
        pull_resource(self.fixture.resource.id)
        self.fixture.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)
        self.assertEqual(self.resource.error_message, "")

    def test_output_includes_usages(self, mock_check_access, mock_docker):
        component_type = self.component.type.encode("utf-8")
        self.assertFalse(
            marketplace_models.ComponentUsage.objects.filter(
                resource=self.resource,
                component=present(
                    present(self.resource.plan).components.first()
                ).component,
            ).exists()
        )
        fixtures.mock_docker_run(
            mock_docker,
            (
                b"Some lines\n"
                + base64.b64encode(
                    b"""{
                    "usages": [
                        {"type": "%s", "amount": 1}
                    ]
                }"""
                    % component_type
                )
            ),
        )
        pull_resource(self.fixture.resource.id)
        self.fixture.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)
        self.assertEqual(self.resource.error_message, "")
        self.assertTrue(
            marketplace_models.ComponentUsage.objects.filter(
                resource=self.resource,
                component=self.component,
            ).exists()
        )

    def test_output_includes_report(self, mock_check_access, mock_docker):
        fixtures.mock_docker_run(
            mock_docker,
            (
                b"Some lines\n"
                + base64.b64encode(
                    b"""{
                    "report": [
                        {"header": "header", "body": "body"}
                    ]
                }"""
                )
            ),
        )
        pull_resource(self.fixture.resource.id)
        self.fixture.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)
        self.assertEqual(self.resource.report, [{"header": "header", "body": "body"}])
