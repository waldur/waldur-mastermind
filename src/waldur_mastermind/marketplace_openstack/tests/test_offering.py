import uuid
from typing import Any, cast
from unittest import mock

from ddt import data, ddt
from django.core.exceptions import ObjectDoesNotExist
from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.common.mixins import UnitPriceMixin
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.management.commands.load_categories import (
    load_category,
)
from waldur_mastermind.marketplace.tests import (
    factories as marketplace_factories,
)
from waldur_mastermind.marketplace_openstack import (
    STORAGE_MODE_DYNAMIC,
    STORAGE_MODE_FIXED,
)
from waldur_mastermind.marketplace_openstack.utils import (
    get_external_ip,
    update_external_addresses_of_resource,
)
from waldur_openstack import models as openstack_models
from waldur_openstack.apps import OpenStackConfig
from waldur_openstack.backend import OpenStackBackend
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests import fixtures as openstack_fixtures
from waldur_openstack.tests.factories import VolumeTypeFactory
from waldur_openstack.tests.fixtures import OpenStackFixture
from waldur_openstack.tests.unittests.test_backend import BaseBackendTestCase
from waldur_openstack.utils import volume_type_name_to_quota_name

from ...marketplace.enums import OPENSTACK_VOLUME_OFFERING
from .utils import BaseOpenStackTest, override_plugin_settings


class PlanComponentsTest(test.APITestCase):
    prices = {
        "cores": 10,
        "ram": 100,
        "storage": 1000,
    }
    quotas = prices

    def setUp(self):
        super().setUp()
        self.category = load_category("vpc")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)

    def test_plan_components_are_validated(self):
        response = self.create_offering()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = marketplace_models.Offering.objects.get(uuid=response.data["uuid"])
        self.assertEqual(offering.plans.first().components.count(), 3)

    def test_plan_components_have_parent(self):
        response = self.create_offering()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = marketplace_models.Offering.objects.get(uuid=response.data["uuid"])
        self.assertEqual(3, offering.components.exclude(parent=None).count())

    def test_plan_without_components_is_valid(self):
        response = self.create_offering(False)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def create_offering(self, components=True):
        fixture = structure_fixtures.ProjectFixture()
        url = marketplace_factories.OfferingFactory.get_list_url()
        self.client.force_authenticate(fixture.owner)
        marketplace_factories.ServiceProviderFactory(customer=fixture.customer)
        payload = cast(
            Any,
            {
                "name": "offering",
                "category": marketplace_factories.CategoryFactory.get_url(
                    self.category
                ),
                "customer": structure_factories.CustomerFactory.get_url(
                    fixture.customer
                ),
                "type": OPENSTACK_TENANT_OFFERING,
                "service_attributes": {
                    "backend_url": "http://example.com/",
                    "username": "root",
                    "password": "secret",
                    "tenant_name": "admin",
                    "external_network_id": uuid.uuid4(),
                },
                "plans": [
                    {
                        "name": "small",
                        "description": "CPU 1",
                        "unit": UnitPriceMixin.Units.PER_DAY,
                        "unit_price": 1010100,
                    }
                ],
            },
        )
        if components:
            payload["plans"][0]["prices"] = self.prices
        with mock.patch("waldur_core.structure.models.ServiceSettings.get_backend"):
            return self.client.post(url, payload)


@ddt
class OpenStackResourceOfferingTest(BaseOpenStackTest):
    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_offering_is_created_when_tenant_creation_is_completed(self, offering_type):
        tenant = self.trigger_offering_creation()

        offering = marketplace_models.Offering.objects.get(type=offering_type)

        self.assertEqual(offering.scope, tenant)
        self.assertEqual(offering.customer, tenant.project.customer)

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    @override_plugin_settings(AUTOMATICALLY_CREATE_PRIVATE_OFFERING=False)
    def test_offering_is_not_created_if_feature_is_disabled(self, offering_type):
        self.trigger_offering_creation()

        self.assertRaises(
            marketplace_models.Offering.DoesNotExist,
            lambda: marketplace_models.Offering.objects.get(type=offering_type),
        )

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_offering_is_not_created_if_tenant_is_not_created_via_marketplace(
        self, offering_type
    ):
        fixture = OpenStackFixture()
        tenant = openstack_models.Tenant.objects.create(
            service_settings=fixture.settings,
            project=fixture.project,
            state=CoreStates.CREATING,
        )

        tenant.set_ok()
        tenant.save()

        self.assertRaises(
            ObjectDoesNotExist,
            marketplace_models.Offering.objects.get,
            type=offering_type,
        )

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_offering_is_archived_when_tenant_is_deleted(self, offering_type):
        tenant = self.trigger_offering_creation()
        tenant.delete()
        offering = marketplace_models.Offering.objects.get(type=offering_type)
        self.assertEqual(offering.state, OfferingStates.ARCHIVED)

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_unarchives_offering_when_existing_one_is_archived(self, offering_type):
        from waldur_mastermind.marketplace_openstack import utils

        tenant = self.trigger_offering_creation()
        offering = marketplace_models.Offering.objects.get(
            type=offering_type, scope=tenant
        )
        offering.state = OfferingStates.ARCHIVED
        offering.save(update_fields=["state"])

        utils.create_offerings_for_volume_and_instance(tenant)

        live_offerings = marketplace_models.Offering.objects.filter(
            type=offering_type, scope=tenant
        ).exclude(state=OfferingStates.ARCHIVED)
        self.assertEqual(list(live_offerings), [offering])

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_tenant_resource_is_exposed_in_offering_details(self, offering_type):
        tenant = self.trigger_offering_creation()
        tenant_resource = marketplace_models.Resource.objects.get(scope=tenant)
        offering = marketplace_models.Offering.objects.get(
            type=offering_type, scope=tenant
        )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        response = self.client.get(
            marketplace_factories.OfferingFactory.get_url(offering)
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["scope_resource_uuid"], tenant_resource.uuid.hex)
        self.assertEqual(response.data["scope_resource_name"], tenant_resource.name)
        self.assertTrue(
            response.data["scope_resource"].endswith(
                marketplace_factories.ResourceFactory.get_url(tenant_resource)
            )
        )

    def trigger_offering_creation(self):
        fixture = OpenStackFixture()
        tenant = openstack_models.Tenant.objects.create(
            service_settings=fixture.settings,
            project=fixture.project,
            state=CoreStates.CREATING,
        )
        resource = marketplace_factories.ResourceFactory(scope=tenant)
        marketplace_factories.OrderFactory(resource=resource)

        tenant.set_ok()
        tenant.save()
        return tenant


@ddt
class PerTenantOfferingServiceAttributesTest(BaseOpenStackTest):
    """A per-tenant offering belongs to the consumer, the cloud it runs on does not."""

    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_OFFERINGS)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        OfferingRole.MANAGER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)

        self.provider = structure_factories.CustomerFactory()
        self.service_settings = structure_factories.ServiceSettingsFactory(
            type=OpenStackConfig.service_name,
            customer=self.provider,
            shared=True,
            backend_url="https://keystone.example.com:5000/v3",
            username="admin",
            password="provider-admin-password",
            options={"tenant_name": "admin"},
        )
        self.consumer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.consumer)
        self.tenant = openstack_models.Tenant.objects.create(
            service_settings=self.service_settings,
            project=self.project,
            state=CoreStates.CREATING,
            user_username="tenant-user",
            user_password="tenant-password",
        )
        self.resource = marketplace_factories.ResourceFactory(
            scope=self.tenant, project=self.project
        )
        marketplace_factories.OrderFactory(resource=self.resource)
        self.tenant.set_ok()
        self.tenant.save()

        self.owner = structure_factories.UserFactory()
        self.consumer.add_user(self.owner, CustomerRole.OWNER)

    def per_tenant_offering(self, offering_type=OPENSTACK_INSTANCE_OFFERING):
        return marketplace_models.Offering.objects.get(
            type=offering_type, project=self.project
        )

    def get_details(self, user, offering):
        self.client.force_authenticate(user)
        return self.client.get(marketplace_factories.OfferingFactory.get_url(offering))

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_consumer_owner_gets_no_credentials(self, offering_type):
        response = self.get_details(self.owner, self.per_tenant_offering(offering_type))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["service_attributes"], {})

    def test_consumer_owner_gets_no_credentials_in_a_list(self):
        offering = self.per_tenant_offering()
        self.client.force_authenticate(self.owner)

        response = self.client.get(marketplace_factories.OfferingFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(row for row in response.data if row["uuid"] == offering.uuid.hex)
        self.assertEqual(row["service_attributes"], {})

    def test_offering_manager_gets_no_credentials(self):
        offering = self.per_tenant_offering()
        manager = structure_factories.UserFactory()
        offering.add_user(manager, OfferingRole.MANAGER)

        response = self.get_details(manager, offering)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["service_attributes"], {})

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_offering_manager_gets_no_credentials_in_a_list(self, offering_type):
        offering = self.per_tenant_offering(offering_type)
        manager = structure_factories.UserFactory()
        offering.add_user(manager, OfferingRole.MANAGER)
        self.client.force_authenticate(manager)

        response = self.client.get(marketplace_factories.OfferingFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row = next(row for row in response.data if row["uuid"] == offering.uuid.hex)
        # The key is rendered only for a caller past the provider-side gate, so
        # an empty value comes from the scope rule rather than from the gate.
        self.assertEqual(row["service_attributes"], {})

    def test_staff_read_them_on_the_service_settings_instead(self):
        staff = structure_factories.UserFactory(is_staff=True)

        offering_response = self.get_details(staff, self.per_tenant_offering())
        settings_response = self.client.get(
            structure_factories.ServiceSettingsFactory.get_url(self.service_settings)
        )

        self.assertEqual(offering_response.status_code, status.HTTP_200_OK)
        self.assertEqual(offering_response.data["service_attributes"], {})
        self.assertEqual(settings_response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            settings_response.data["options"]["password"], "provider-admin-password"
        )

    def test_provider_owner_reads_the_settings_of_their_own_offering(self):
        owner = structure_factories.UserFactory()
        self.provider.add_user(owner, CustomerRole.OWNER)
        offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.service_settings,
            customer=self.provider,
        )

        response = self.get_details(owner, offering)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["service_attributes"]["password"],
            "provider-admin-password",
        )


class OfferingComponentForVolumeTypeTest(test.APITestCase):
    def setUp(self) -> None:
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.fixture.settings,
            plugin_options={"storage_mode": STORAGE_MODE_DYNAMIC},
        )
        self.volume_type = self.fixture.volume_type

    def test_offering_component_for_volume_type_is_created(self):
        component = marketplace_models.OfferingComponent.objects.get(
            scope=self.volume_type
        )
        self.assertEqual(component.offering, self.offering)
        self.assertEqual(
            component.billing_type,
            BillingTypes.LIMIT,
        )
        self.assertEqual(component.name, "Storage (%s)" % self.volume_type.name)
        self.assertEqual(
            component.type, volume_type_name_to_quota_name(self.volume_type.name)
        )

    def test_offering_component_for_volume_type_is_not_created_if_storage_mode_is_fixed(
        self,
    ):
        self.offering.plugin_options = {"storage_mode": STORAGE_MODE_FIXED}
        self.offering.save()

        new_volume_type = VolumeTypeFactory(settings=self.fixture.settings)

        self.assertFalse(
            marketplace_models.OfferingComponent.objects.filter(
                scope=new_volume_type
            ).exists()
        )

    def test_offering_component_name_is_updated(self):
        self.volume_type.name = "new name"
        self.volume_type.save()
        component = marketplace_models.OfferingComponent.objects.get(
            scope=self.volume_type
        )
        self.assertEqual(component.name, "Storage (%s)" % self.volume_type.name)

    def _resync_volume_type(self):
        # The same write the backend pull makes for every volume type on each sync.
        openstack_models.VolumeType.objects.update_or_create(
            settings=self.volume_type.settings,
            backend_id=self.volume_type.backend_id,
            defaults={
                "name": self.volume_type.name,
                "description": self.volume_type.description,
                "disabled": self.volume_type.disabled,
            },
        )

    def test_provider_accounting_survives_volume_type_resync(self):
        component = marketplace_models.OfferingComponent.objects.get(
            scope=self.volume_type
        )
        component.billing_type = BillingTypes.USAGE
        component.measured_unit = "GB-hours"
        component.save()

        self._resync_volume_type()

        component.refresh_from_db()
        self.assertEqual(component.billing_type, BillingTypes.USAGE)
        self.assertEqual(component.measured_unit, "GB-hours")

    def test_prepaid_component_survives_volume_type_resync(self):
        component = marketplace_models.OfferingComponent.objects.get(
            scope=self.volume_type
        )
        component.billing_type = BillingTypes.ONE_TIME
        component.is_prepaid = True
        component.save()

        self._resync_volume_type()

        component.refresh_from_db()
        self.assertEqual(component.billing_type, BillingTypes.ONE_TIME)
        self.assertTrue(component.is_prepaid)

    def test_offering_component_is_deleted(self):
        self.volume_type.delete()
        self.assertRaises(
            marketplace_models.OfferingComponent.DoesNotExist,
            marketplace_models.OfferingComponent.objects.get,
            scope=self.volume_type,
        )

    def set_storage_mode(self, storage_mode):
        url = marketplace_factories.OfferingFactory.get_url(
            self.offering, "update_integration"
        )
        new_options = {
            "plugin_options": {"storage_mode": storage_mode},
        }

        self.client.force_authenticate(self.fixture.staff)
        return self.client.post(url, new_options)

    def test_switch_from_fixed_to_dynamic_billing(self):
        self.offering.plugin_options = {"storage_mode": STORAGE_MODE_FIXED}
        response = self.set_storage_mode(STORAGE_MODE_DYNAMIC)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["storage_mode"], STORAGE_MODE_DYNAMIC
        )

    def test_switch_from_dynamic_to_fixed_billing(self):
        self.offering.plugin_options = {"storage_mode": STORAGE_MODE_DYNAMIC}
        response = self.set_storage_mode(STORAGE_MODE_FIXED)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["storage_mode"], STORAGE_MODE_FIXED
        )


class OfferingCreateTest(BaseBackendTestCase):
    def setUp(self):
        super().setUp()
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.customer_url = structure_factories.CustomerFactory.get_url(
            customer=self.fixture.customer
        )
        marketplace_factories.ServiceProviderFactory(customer=self.fixture.customer)
        self.category_url = marketplace_factories.CategoryFactory.get_url()
        self.url = marketplace_factories.OfferingFactory.get_list_url()
        patcher = mock.patch(
            "waldur_mastermind.marketplace_openstack.views.TenantCreateExecutor"
        )
        patcher.start()

    def tearDown(self):
        mock.patch.stopall()

    def test_create_offering(self):
        payload = self._get_payload()
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, payload)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            marketplace_models.Offering.objects.filter(name="TEST").exists()
        )
        self.assertTrue(
            marketplace_models.OfferingComponent.objects.filter(
                offering__name="TEST"
            ).exists()
        )
        component = marketplace_models.OfferingComponent.objects.get(
            offering__name="TEST", type="cores"
        )
        self.assertEqual(component.article_code, "artcode1")
        self.assertEqual(component.min_value, 1)
        self.assertEqual(component.max_value, 100)
        self.assertEqual(component.max_available_limit, 200)

    def _get_payload(self):
        return {
            "name": "TEST",
            "category": self.category_url,
            "customer": self.customer_url,
            "type": OPENSTACK_TENANT_OFFERING,
            "service_attributes": {
                "backend_url": "https://193.0.0.1:5000/v3/",
                "username": "admin",
                "password": "password",
                "tenant_name": "admin",
                "external_network_id": "admin",
            },
            "shared": True,
            "attributes": {},
            "plugin_options": {"storage_mode": "fixed"},
            "components": [
                {
                    "type": "cores",
                    "name": "Cores",
                    "measured_unit": "cores",
                    "billing_type": "limit",
                    "limit_period": None,
                    "article_code": "artcode1",
                    "min_value": 1,
                    "max_value": 100,
                    "max_available_limit": 200,
                },
                {
                    "type": "ram",
                    "name": "RAM",
                    "measured_unit": "GB",
                    "billing_type": "limit",
                    "limit_period": None,
                    "article_code": "artcode2",
                    "min_value": 1024,
                    "max_value": 102400,
                    "max_available_limit": 204800,
                },
                {
                    "type": "storage",
                    "name": "Storage",
                    "measured_unit": "GB",
                    "billing_type": "limit",
                    "limit_period": None,
                    "article_code": "artcode3",
                    "min_value": 1024,
                    "max_value": 102400,
                    "max_available_limit": 204800,
                },
            ],
        }

    def test_create_offering_with_limits(self):
        payload = self._get_payload()
        payload.pop("components")
        payload["limits"] = {
            "cores": {"min": 1, "max": 100, "max_available_limit": 200},
            "ram": {"min": 1024, "max": 102400, "max_available_limit": 204800},
            "storage": {"min": 1024, "max": 102400, "max_available_limit": 204800},
        }
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(self.url, payload)

        # Assert
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            marketplace_models.Offering.objects.filter(name="TEST").exists()
        )
        self.assertTrue(
            marketplace_models.OfferingComponent.objects.filter(
                offering__name="TEST"
            ).exists()
        )
        component = marketplace_models.OfferingComponent.objects.get(
            offering__name="TEST", type="cores"
        )
        self.assertEqual(component.min_value, 1)
        self.assertEqual(component.max_value, 100)
        self.assertEqual(component.max_available_limit, 200)


@ddt
class OfferingUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, scope=self.fixture.settings
        )
        self.component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="cores",
            article_code="article_code",
        )
        self.url = marketplace_factories.OfferingFactory.get_url(
            self.offering, "update_offering_component"
        )

    def test_update_article_code(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            self.url,
            {
                "uuid": self.component.uuid.hex,
                "article_code": "new_article_code",
            },
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.component.refresh_from_db()
        self.assertEqual(self.component.article_code, "new_article_code")

    def test_validate_extra_components(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            self.url,
            {
                "type": "extra",
                "name": "extra",
                "measured_unit": "hours",
                "billing_type": "fixed",
            },
        )

        # Assert
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OfferingDetailsTest(test.APITestCase):
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, scope=self.fixture.settings
        )
        marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="cores"
        )
        marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="ram"
        )
        marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="storage"
        )
        marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="gigabytes_ssd"
        )
        self.url = marketplace_factories.OfferingFactory.get_url(offering=self.offering)

    def test_when_storage_mode_is_fixed_offering_components_are_filtered(self):
        self.offering.plugin_options["storage_mode"] = STORAGE_MODE_FIXED
        self.offering.save()

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)
        actual_types = {component["type"] for component in response.data["components"]}
        expected_types = {"cores", "ram", "storage"}
        self.assertEqual(actual_types, expected_types)

    def test_when_storage_mode_is_dynamic_offering_components_are_filtered(self):
        self.offering.plugin_options["storage_mode"] = STORAGE_MODE_DYNAMIC
        self.offering.save()

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)
        actual_types = {component["type"] for component in response.data["components"]}
        expected_types = {"cores", "ram", "gigabytes_ssd"}
        self.assertEqual(actual_types, expected_types)


class OfferingQuotasVisibilityTest(test.APITestCase):
    """The public payload may carry tenant quotas, but not provider capacity.

    The tenant offering is scoped to the provider's service settings; the
    per-tenant offerings created for it are scoped to a single customer's tenant.
    """

    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.fixture.settings.set_quota_limit("vcpu", 100)
        self.fixture.settings.set_quota_usage("vcpu", 40)
        self.tenant_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            shared=True,
            scope=self.fixture.settings,
        )
        marketplace_factories.PlanFactory(offering=self.tenant_offering)

        self.tenant = self.fixture.tenant
        self.tenant.set_quota_limit("vcpu", 8)
        self.tenant.set_quota_usage("vcpu", 3)
        self.instance_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            shared=False,
            customer=self.tenant.project.customer,
            project=self.tenant.project,
            parent=self.tenant_offering,
            scope=self.tenant,
        )

    def _get_public_quotas(self, offering):
        self.client.force_authenticate(self.fixture.staff)
        url = marketplace_factories.OfferingFactory.get_public_url(offering)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {quota["name"]: quota for quota in response.data["quotas"]}

    def test_tenant_offering_conceals_provider_capacity(self):
        self.assertEqual(self._get_public_quotas(self.tenant_offering), {})

    def test_per_tenant_offering_exposes_tenant_quotas(self):
        quotas = self._get_public_quotas(self.instance_offering)
        self.assertEqual(quotas["vcpu"], {"name": "vcpu", "usage": 3, "limit": 8})


@ddt
class OfferingNameTest(test.APITestCase):
    def setUp(self):
        self.fixture = OpenStackFixture()

    @data(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING)
    def test_renaming_openstack_tenant_should_also_rename_linked_private_offerings(
        self, offering_type
    ):
        offering = marketplace_factories.OfferingFactory(
            type=offering_type,
            scope=self.fixture.tenant,
        )
        self.fixture.tenant.name = "new_name"
        self.fixture.tenant.save()
        offering.refresh_from_db()
        self.assertTrue("new_name" in offering.name)


class RouterExternalIPTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.UserFixture()
        self.router = openstack_factories.RouterFactory(fixed_ips=["100.100.100.1"])
        self.external_ips = [
            {
                "floating_ip": "100.100.100.0/24",
                "external_ip": "200.200.200.0/24",
            }
        ]
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            secret_options={"ipv4_external_ip_mapping": self.external_ips},
        )
        self.resource = marketplace_factories.ResourceFactory(
            offering=self.offering, scope=self.router.tenant
        )
        self.url = openstack_factories.RouterFactory.get_url(self.router)
        self.client.force_authenticate(self.fixture.staff)

    def test_external_ips_has_been_added(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["offering_external_ips"], ["200.200.200.1"])

    def test_external_ips_has_not_been_added(self):
        self.router.fixed_ips = ["1.100.100.1"]
        self.router.save()
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["offering_external_ips"], [])


class InstanceExternalIPTest(test.APITestCase):
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.instance = self.fixture.instance
        self.external_ips = [
            {
                "floating_ip": "100.100.100.0/24",
                "external_ip": "200.200.200.0/24",
            }
        ]
        self.parent_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            secret_options={"ipv4_external_ip_mapping": self.external_ips},
        )
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            parent=self.parent_offering,
        )
        self.resource = marketplace_factories.ResourceFactory(offering=self.offering)
        self.resource.scope = self.fixture.instance
        self.resource.save()

        self.url = marketplace_factories.ResourceFactory.get_url(
            self.resource, "details"
        )
        self.client.force_authenticate(self.fixture.staff)

    def test_external_ips_has_been_added(self):
        floating_ip = openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="100.100.100.1",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, "200.200.200.1")
        self.parent_offering.secret_options["ipv4_external_ip_mapping"] = [
            {
                "floating_ip": "100.100.100.0/24",
                "external_ip": "250.250.250.0/24",
            }
        ]
        self.parent_offering.save()
        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, "250.250.250.1")

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["external_address"], {"250.250.250.1"})

    def test_external_ips_has_not_been_added(self):
        floating_ip = openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="1.100.100.1",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, None)

    def test_filter(self):
        openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="100.100.100.1",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="100.100.100.2",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        marketplace_factories.ResourceFactory()
        url = marketplace_factories.ResourceFactory.get_list_url()
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

        response = self.client.get(url, {"query": "200.200.200.2"})
        self.assertEqual(len(response.data), 1)


class ImportedFloatingIPExternalMappingTest(test.APITestCase):
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.parent_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            secret_options={
                "ipv4_external_ip_mapping": [
                    {
                        "floating_ip": "100.100.100.0/24",
                        "external_ip": "200.200.200.0/24",
                    }
                ]
            },
        )
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            parent=self.parent_offering,
        )
        self.resource = marketplace_factories.ResourceFactory(offering=self.offering)

    def test_imported_floating_ip_gets_external_address_on_creation(self):
        # Simulate creating a floating IP via import (created=True signal)
        floating_ip = openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="100.100.100.50",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )

        # Create marketplace resource for the instance
        marketplace_factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
        )

        # Trigger the signal manually as if the floating IP was just imported
        from waldur_mastermind.marketplace_openstack.handlers import (
            update_floating_ip_external_addresses,
        )

        update_floating_ip_external_addresses(
            sender=floating_ip.__class__, instance=floating_ip, created=True
        )

        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, "200.200.200.50")

    def test_imported_floating_ip_without_matching_network_gets_no_external_address(
        self,
    ):
        # Simulate creating a floating IP via import with non-matching IP
        floating_ip = openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="192.168.1.50",  # Different network
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )

        # Create marketplace resource for the instance
        marketplace_factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
        )

        # Trigger the signal manually as if the floating IP was just imported
        from waldur_mastermind.marketplace_openstack.handlers import (
            update_floating_ip_external_addresses,
        )

        update_floating_ip_external_addresses(
            sender=floating_ip.__class__, instance=floating_ip, created=True
        )

        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, None)

    def test_floating_ip_gets_external_address_when_port_attached_later(self):
        # A floating IP is frequently allocated with its address first and only
        # associated to an instance port in a later save (e.g. during pull),
        # which does not change the address. The external_address (1:1 NAT
        # public IP) must still be computed once the port is attached, otherwise
        # the VM looks like it has no public IP when it actually does.
        floating_ip = openstack_factories.FloatingIPFactory(
            port=None,
            address="100.100.100.50",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        marketplace_factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
        )

        # Not attached to any instance yet, so no mapping can be resolved.
        floating_ip.refresh_from_db()
        self.assertIsNone(floating_ip.external_address)

        # Attach to the instance port in a save that changes only the port.
        floating_ip.port = self.fixture.port
        floating_ip.save()

        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, "200.200.200.50")

    def test_external_address_is_cleared_when_floating_ip_address_is_removed(self):
        # When a floating IP loses its address, its external_address must be
        # reset to None. external_address is a GenericIPAddressField, so it must
        # not be assigned a list.
        marketplace_factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
        )
        floating_ip = openstack_factories.FloatingIPFactory(
            port=self.fixture.port,
            address="100.100.100.50",
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.external_address, "200.200.200.50")

        floating_ip.address = None
        floating_ip.save()

        floating_ip.refresh_from_db()
        self.assertIsNone(floating_ip.external_address)


class PullFloatingIpExternalMappingTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.mocked_neutron = mock.patch("neutronclient.v2_0.client.Client").start()()
        openstack_fixtures.mock_session()
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.parent_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            secret_options={
                "ipv4_external_ip_mapping": [
                    {
                        "floating_ip": "100.100.100.0/24",
                        "external_ip": "200.200.200.0/24",
                    }
                ]
            },
        )
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING,
            parent=self.parent_offering,
        )
        marketplace_factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
        )
        self.backend = OpenStackBackend(self.fixture.tenant.service_settings)

    def tearDown(self):
        super().tearDown()
        mock.patch.stopall()

    def test_pull_computes_external_address_when_port_gets_attached(self):
        # Reproduces the real production trigger: the floating IP already has
        # an address but is bound to a port that is not on the instance; a pull
        # rebinds it to the instance's port in a save that only changes `port`.
        instance = self.fixture.instance
        subnet = self.fixture.subnet
        detached_port = openstack_factories.PortFactory(
            tenant=self.fixture.tenant,
            subnet=subnet,
            backend_id="port_detached",
            fixed_ips=[{"ip_address": "192.168.42.10", "subnet_id": subnet.backend_id}],
        )
        instance_port = openstack_factories.PortFactory(
            tenant=self.fixture.tenant,
            subnet=subnet,
            backend_id="port_instance",
            fixed_ips=[{"ip_address": "192.168.42.20", "subnet_id": subnet.backend_id}],
            instance=instance,
        )
        floating_ip = openstack_factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            address="100.100.100.50",
            port=detached_port,
        )
        # Bound to a port with no instance, so the mapping cannot resolve yet.
        floating_ip.refresh_from_db()
        self.assertIsNone(floating_ip.external_address)

        self.mocked_neutron.list_floatingips.return_value = {
            "floatingips": [
                {
                    "floating_ip_address": floating_ip.address,
                    "floating_network_id": "backend_network_id",
                    "status": "DOWN",
                    "id": floating_ip.backend_id,
                    "port_id": instance_port.backend_id,
                }
            ]
        }

        self.backend.pull_instance_floating_ips(instance)

        floating_ip.refresh_from_db()
        self.assertEqual(floating_ip.port, instance_port)
        self.assertEqual(floating_ip.external_address, "200.200.200.50")

    def test_pull_detaching_floating_ip_stops_vm_being_found_by_it(self):
        # A floating IP disassociated outside Waldur is detached by the pull's
        # stale-ids branch, which must reach the same handlers as a save.
        instance = self.fixture.instance
        resource = marketplace_models.Resource.objects.get(
            object_id=instance.id, offering=self.offering
        )
        port = openstack_factories.PortFactory(
            tenant=self.fixture.tenant,
            backend_id="port_vm",
            instance=instance,
        )
        floating_ip = openstack_factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            address="100.100.100.51",
            port=port,
            state=CoreStates.OK,
            backend_id="fip_stale",
        )
        resource.refresh_from_db()
        self.assertEqual(
            resource.backend_metadata["external_address"], ["200.200.200.51"]
        )
        self.mocked_neutron.list_floatingips.return_value = {"floatingips": []}

        self.backend.pull_instance_floating_ips(instance)

        floating_ip.refresh_from_db()
        self.assertIsNone(floating_ip.port)
        resource.refresh_from_db()
        self.assertEqual(resource.backend_metadata["external_address"], [])


class ExternalIPMappingAddressFamilyTest(test.APITestCase):
    # The mapping is a 1:1 NAT of IPv4 addresses into a public range. IPv6 is
    # routed, not NATed: an IPv6 address on the provider's external network is
    # reachable as it is, while one on a tenant subnet is not external at all.
    # Neither may be cut into octets.
    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            scope=self.fixture.settings,
            secret_options={
                "ipv4_external_ip_mapping": [
                    {
                        "floating_ip": "100.100.100.0/24",
                        "external_ip": "200.200.200.0/24",
                    }
                ]
            },
        )

    def test_ipv4_address_is_mapped_as_before(self):
        self.assertEqual(
            get_external_ip(self.offering, "100.100.100.7"), "200.200.200.7"
        )

    def test_ipv4_address_outside_mapping_is_not_mapped(self):
        self.assertIsNone(get_external_ip(self.offering, "1.100.100.7"))

    def _external_subnet(self, cidr, ip_version=6, public_ip_range=""):
        return openstack_factories.ExternalSubnetFactory(
            network=openstack_factories.ExternalNetworkFactory(
                settings=self.fixture.settings
            ),
            cidr=cidr,
            gateway_ip=None,
            ip_version=ip_version,
            public_ip_range=public_ip_range,
        )

    def test_ipv6_address_on_external_subnet_is_reported_unchanged(self):
        self._external_subnet("2001:db8::/64")
        self.assertEqual(get_external_ip(self.offering, "2001:db8::7"), "2001:db8::7")

    def test_ipv6_address_off_external_subnets_is_not_external(self):
        self._external_subnet("2001:db8::/64")
        self.assertIsNone(get_external_ip(self.offering, "fd00:a:1::5"))

    def test_ipv6_address_without_external_subnets_is_not_external(self):
        self.assertIsNone(get_external_ip(self.offering, "2001:db8::7"))

    def test_ipv6_address_matching_an_ipv6_mapping_entry_is_not_translated(self):
        self.offering.secret_options["ipv4_external_ip_mapping"] = [
            {"floating_ip": "2001:db8::/64", "external_ip": "2001:db8:1::/64"}
        ]
        self.offering.save()
        self.assertIsNone(get_external_ip(self.offering, "2001:db8::7"))

    def test_ipv6_address_in_external_subnet_with_public_range_is_unchanged(self):
        self.offering.secret_options = {}
        self.offering.save()
        self._external_subnet("2001:db8::/64", public_ip_range="203.0.113.0/24")
        self.assertEqual(get_external_ip(self.offering, "2001:db8::7"), "2001:db8::7")

    def test_internal_ipv6_router_interface_is_not_external(self):
        self.offering.secret_options = {}
        self.offering.save()
        self._external_subnet(
            "fd6e:7a1d:5c00:ff::/64", public_ip_range="203.0.113.0/24"
        )
        self.assertIsNone(
            get_external_ip(self.offering, "fd00:a:2:0:f816:3eff:fe17:6434")
        )

    def test_ipv4_address_in_external_subnet_with_public_range_is_mapped(self):
        self.offering.secret_options = {}
        self.offering.save()
        openstack_factories.ExternalSubnetFactory(
            network=openstack_factories.ExternalNetworkFactory(
                settings=self.fixture.settings
            ),
            cidr="10.0.0.0/24",
            public_ip_range="203.0.113.0/24",
        )
        self.assertEqual(get_external_ip(self.offering, "10.0.0.9"), "203.0.113.9")

    def test_no_mapping_configured_reports_nothing_for_either_family(self):
        self.offering.secret_options = {}
        self.offering.save()
        self.assertIsNone(get_external_ip(self.offering, "100.100.100.7"))
        self.assertIsNone(get_external_ip(self.offering, "2001:db8::7"))

    def test_no_mapping_configured_reports_nothing_even_on_external_subnet(self):
        self.offering.secret_options = {}
        self.offering.save()
        self._external_subnet("2001:db8::/64")
        self._external_subnet("10.0.0.0/24", ip_version=4)
        self.assertIsNone(get_external_ip(self.offering, "2001:db8::7"))
        self.assertIsNone(get_external_ip(self.offering, "10.0.0.9"))

    def _get_router_external_ips(self, fixed_ips):
        router = openstack_factories.RouterFactory(fixed_ips=fixed_ips)
        marketplace_factories.ResourceFactory(
            offering=self.offering, scope=router.tenant
        )
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(openstack_factories.RouterFactory.get_url(router))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["offering_external_ips"]

    def test_dual_stack_router_reports_only_external_addresses(self):
        self._external_subnet("2001:db8::/64")
        self.assertEqual(
            self._get_router_external_ips(
                ["100.100.100.1", "2001:db8::1", "fd00:a:1::1"]
            ),
            ["200.200.200.1", "2001:db8::1"],
        )

    def test_ipv6_only_router_reports_only_its_external_gateway(self):
        self.offering.secret_options = {}
        self.offering.save()
        self._external_subnet(
            "fd6e:7a1d:5c00:ff::/64", public_ip_range="203.0.113.0/24"
        )
        self.assertEqual(
            self._get_router_external_ips(
                [
                    "fd00:a:2:0:f816:3eff:fe17:6434",
                    "fd00:a:1::",
                    "fd6e:7a1d:5c00:ff::2d9",
                ]
            ),
            ["fd6e:7a1d:5c00:ff::2d9"],
        )

    def test_instance_with_only_ipv6_addresses_does_not_raise(self):
        instance_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING, parent=self.offering
        )
        resource = marketplace_factories.ResourceFactory(
            offering=instance_offering, scope=self.fixture.instance
        )
        openstack_factories.PortFactory(
            tenant=self.fixture.tenant,
            subnet=self.fixture.subnet,
            instance=self.fixture.instance,
            fixed_ips=[
                {
                    "ip_address": "2001:db8::10",
                    "subnet_id": self.fixture.subnet.backend_id,
                }
            ],
        )

        update_external_addresses_of_resource(resource)

        self.assertEqual(resource.backend_metadata["external_address"], [])


class UpdateSecretOptionsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.UserFixture()
        self.secret_options = {
            "ipv4_external_ip_mapping": [
                {
                    "floating_ip": "100.100.100.0/24",
                    "external_ip": "200.200.200.0/24",
                }
            ]
        }
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
        )
        self.url = marketplace_factories.OfferingFactory.get_url(
            self.offering, "update_integration"
        )
        self.client.force_authenticate(self.fixture.staff)

    def test_update_ipv4_external_ip_mapping(self):
        response = self.client.post(
            self.url, data={"secret_options": self.secret_options}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.secret_options, self.secret_options)


class OfferingPluginOptionsMaxSecurityGroupsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            customer=self.fixture.customer,
        )
        self.url = marketplace_factories.OfferingFactory.get_url(
            self.offering, "update_integration"
        )
        self.client.force_authenticate(self.fixture.staff)

    def test_offering_max_security_groups_integration(self):
        """Test that max_security_groups can be set and retrieved through plugin_options"""
        plugin_options = {
            "max_instances": 5,
            "max_volumes": 10,
            "max_security_groups": 20,
        }

        response = self.client.post(self.url, data={"plugin_options": plugin_options})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.offering.refresh_from_db()
        self.assertEqual(self.offering.plugin_options["max_instances"], 5)
        self.assertEqual(self.offering.plugin_options["max_volumes"], 10)
        self.assertEqual(self.offering.plugin_options["max_security_groups"], 20)

    def test_offering_max_security_groups_serializer_validation(self):
        """Test that max_security_groups is properly validated by the serializer"""
        # Test with invalid (negative) value
        plugin_options = {
            "max_security_groups": -1,
        }

        response = self.client.post(self.url, data={"plugin_options": plugin_options})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Test with valid value
        plugin_options = {
            "max_security_groups": 25,
        }

        response = self.client.post(self.url, data={"plugin_options": plugin_options})
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.offering.refresh_from_db()
        self.assertEqual(self.offering.plugin_options["max_security_groups"], 25)


class ConfigDriveDefaultPublicFieldTest(test.APITestCase):
    """config_drive_default reflects the provider service_settings.options value."""

    def _create_offering(self, options=None):
        offering = marketplace_factories.OfferingFactory(state=OfferingStates.ACTIVE)
        if options is not None:
            offering.scope = structure_factories.ServiceSettingsFactory(options=options)
            offering.save()
        return offering

    def test_returns_true_when_provider_enables_config_drive(self):
        offering = self._create_offering(options={"config_drive": True})
        url = marketplace_factories.OfferingFactory.get_public_url(offering)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["config_drive_default"], True)

    def test_returns_false_when_provider_disables_config_drive(self):
        offering = self._create_offering(options={"config_drive": False})
        url = marketplace_factories.OfferingFactory.get_public_url(offering)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["config_drive_default"], False)

    def test_returns_false_when_option_unset(self):
        offering = self._create_offering(options={})
        url = marketplace_factories.OfferingFactory.get_public_url(offering)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["config_drive_default"], False)

    def test_returns_false_when_offering_has_no_service_settings(self):
        offering = self._create_offering(options=None)
        url = marketplace_factories.OfferingFactory.get_public_url(offering)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["config_drive_default"], False)
