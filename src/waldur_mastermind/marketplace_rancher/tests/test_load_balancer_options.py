from rest_framework import test

from waldur_mastermind.marketplace.enums import RANCHER_OFFERING, OrderStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_rancher.const import DEPLOYMENT_MODE_MANAGED
from waldur_mastermind.marketplace_rancher.processors import RancherCreateProcessor
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests import fixtures as openstack_fixtures
from waldur_rancher.tests import factories as rancher_factories


class LoadBalancerCloudInitTemplateTest(test.APITestCase):
    """A managed cluster's load balancer is not created without its cloud-init.

    Without the template the VM would boot with no configuration, and the
    cluster would come up behind a load balancer that forwards nothing.
    """

    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.tenant = self.fixture.tenant
        settings = self.tenant.service_settings
        flavor = openstack_factories.FlavorFactory(settings=settings)
        image = openstack_factories.ImageFactory(settings=settings)
        openstack_factories.SubNetFactory(
            tenant=self.tenant,
            service_settings=settings,
            network__tenant=self.tenant,
            network__service_settings=settings,
        )

        self.offering = marketplace_factories.OfferingFactory(
            type=RANCHER_OFFERING,
            scope=rancher_factories.RancherServiceSettingsFactory(),
        )
        self.offering.plugin_options.update(
            {
                "deployment_mode": DEPLOYMENT_MODE_MANAGED,
                "managed_rancher_load_balancer_flavor_name": flavor.name,
                "managed_rancher_load_balancer_system_volume_size_gb": 20,
                "managed_rancher_load_balancer_data_volume_size_gb": 10,
            }
        )
        self.offering.secret_options.update({"base_image_name": image.name})
        self.offering.save()

        order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            created_by=self.fixture.owner,
            offering=self.offering,
            attributes={"name": "cluster"},
            state=OrderStates.EXECUTING,
        )
        self.processor = RancherCreateProcessor(order)

    def test_missing_template_stops_the_load_balancer(self):
        with self.assertRaisesMessage(
            ValueError,
            "missing secret option 'managed_rancher_load_balancer_cloud_init_template'",
        ):
            self.processor.create_load_balancers(
                self.fixture.owner, self.fixture.project, [self.tenant]
            )
