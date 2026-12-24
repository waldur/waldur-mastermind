"""Order inputs that refer to existing resources of the provider's offerings."""

import copy
from typing import Any, cast

from ddt import data, ddt
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog.options import resource_references
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.option_registry import validate_options
from waldur_mastermind.marketplace.orders.utils import resource_options_from_attributes
from waldur_mastermind.marketplace.resources import option_references
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.test_order_crud import BaseOrderCreateTest
from waldur_mastermind.proposal.utils import normalize_option_values


def reference_option(offering_uuids, **config):
    return {
        "type": "resource_reference",
        "label": "Platform",
        "required": True,
        "resource_reference_config": {
            "offering_uuids": [value.hex for value in offering_uuids],
            **config,
        },
    }


class ResourceReferenceSettingsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.provider = self.fixture.customer
        self.platform = factories.OfferingFactory(customer=self.provider)
        self.addon = factories.OfferingFactory(customer=self.provider)
        self.client.force_authenticate(self.fixture.staff)

    def save_options(self, option):
        return self.client.post(
            factories.OfferingFactory.get_url(self.addon, "update_options"),
            {"options": {"order": ["platform"], "options": {"platform": option}}},
            format="json",
        )

    def test_settings_default_to_one_ok_resource_in_the_project(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data=reference_option([self.platform.uuid])
        )

        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(
            dict(serializer.validated_data["resource_reference_config"]),
            {
                "offering_uuids": [self.platform.uuid.hex],
                "scope": "project",
                "allowed_states": ["OK"],
                "max_count": 1,
            },
        )

    def test_settings_are_required(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data={"type": "resource_reference", "label": "Platform"}
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("resource_reference_config", serializer.errors)

    def test_minimum_above_maximum_is_refused(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data=reference_option([self.platform.uuid], min_count=3, max_count=2)
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("max_count", str(serializer.errors))

    def test_terminated_is_not_an_allowed_state(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data=reference_option([self.platform.uuid], allowed_states=["Terminated"])
        )

        self.assertFalse(serializer.is_valid())

    def test_own_offering_is_saved(self):
        response = self.save_options(reference_option([self.platform.uuid]))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.addon.refresh_from_db()
        self.assertEqual(
            self.addon.options["options"]["platform"]["resource_reference_config"][
                "offering_uuids"
            ],
            [self.platform.uuid.hex],
        )

    def test_imported_uuids_are_normalized_and_bad_ones_refused(self):
        options = {"options": {"platform": reference_option([self.platform.uuid])}}
        config = options["options"]["platform"]["resource_reference_config"]
        config["offering_uuids"] = [str(self.platform.uuid).upper()]

        resource_references.check_offering_references(options, self.provider)

        self.assertEqual(config["offering_uuids"], [self.platform.uuid.hex])
        config["offering_uuids"] = ["not-a-uuid"]
        with self.assertRaises(ValidationError):
            resource_references.check_offering_references(options, self.provider)

    def test_minimum_without_maximum_is_reported_on_the_minimum(self):
        serializer = catalog_serializers.OptionFieldSerializer(
            data=reference_option([self.platform.uuid], min_count=2)
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn("min_count", str(serializer.errors))

    def test_offering_created_with_a_reference_option_is_returned(self):
        factories.ServiceProviderFactory(customer=self.provider)
        response = self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": "Add-on",
                "category": factories.CategoryFactory.get_url(),
                "customer": structure_factories.CustomerFactory.get_url(self.provider),
                "type": "Marketplace.Basic",
                "options": {
                    "order": ["platform"],
                    "options": {"platform": reference_option([self.platform.uuid])},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = response.data["options"]["options"]["platform"][
            "resource_reference_config"
        ]
        self.assertEqual(config["offering_uuids"], [self.platform.uuid.hex])

    def test_resource_option_is_returned_in_the_stored_form(self):
        # Taken in any form, given back as the 32 hex digits it is stored as.
        factories.ServiceProviderFactory(customer=self.provider)
        option = reference_option([self.platform.uuid])
        option["resource_reference_config"]["offering_uuids"] = [
            str(self.platform.uuid).upper()
        ]
        response = self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": "Add-on",
                "category": factories.CategoryFactory.get_url(),
                "customer": structure_factories.CustomerFactory.get_url(self.provider),
                "type": "Marketplace.Basic",
                "resource_options": {
                    "order": ["platform"],
                    "options": {"platform": option},
                },
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = response.data["resource_options"]["options"]["platform"][
            "resource_reference_config"
        ]
        self.assertEqual(config["offering_uuids"], [self.platform.uuid.hex])

    def test_another_providers_offering_is_refused(self):
        foreign = factories.OfferingFactory()

        response = self.save_options(reference_option([foreign.uuid]))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not one of this service provider", str(response.data))


@ddt
class ResourceReferenceOrderTest(BaseOrderCreateTest):
    def setUp(self):
        super().setUp()
        self.provider = structure_factories.CustomerFactory()
        self.platform = factories.OfferingFactory(
            customer=self.provider, state=OfferingStates.ACTIVE, name="Platform B"
        )

    def make_addon(self, **config):
        return factories.OfferingFactory(
            customer=self.provider,
            state=OfferingStates.ACTIVE,
            options={
                "order": ["platform"],
                "options": {
                    "platform": reference_option([self.platform.uuid], **config)
                },
            },
        )

    def make_platform_resource(self, project=None, state=ResourceStates.OK):
        return factories.ResourceFactory(
            offering=self.platform, project=project or self.project, state=state
        )

    def order(self, addon, value):
        return self.create_order(
            self.fixture.staff, addon, add_payload={"attributes": {"platform": value}}
        )

    def test_resource_of_the_offering_in_the_project_is_stored_described(self):
        resource = self.make_platform_resource()

        response = self.order(self.make_addon(), [resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["attributes"]["platform"],
            [
                {
                    "uuid": resource.uuid.hex,
                    "name": resource.name,
                    "offering_uuid": self.platform.uuid.hex,
                    "offering_name": "Platform B",
                    "project_uuid": self.project.uuid.hex,
                    "project_name": self.project.name,
                }
            ],
        )

    def test_names_sent_with_the_value_are_not_stored(self):
        resource = self.make_platform_resource()

        response = self.order(
            self.make_addon(), [{"uuid": resource.uuid.hex, "name": "forged"}]
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["attributes"]["platform"][0]["name"], resource.name
        )

    def test_required_reference_without_a_resource_is_refused(self):
        response = self.order(self.make_addon(), [])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("platform", response.data)

    def test_resource_of_another_offering_is_refused(self):
        other = factories.ResourceFactory(
            offering=factories.OfferingFactory(customer=self.provider),
            project=self.project,
            state=ResourceStates.OK,
        )

        response = self.order(self.make_addon(), [other.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not one this input accepts", str(response.data))

    def test_resource_in_another_project_is_refused_in_project_scope(self):
        sibling = structure_factories.ProjectFactory(customer=self.project.customer)
        resource = self.make_platform_resource(project=sibling)

        response = self.order(self.make_addon(), [resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("in the order's project", str(response.data))

    def test_project_member_cannot_refer_to_a_project_it_has_no_role_in(self):
        sibling = structure_factories.ProjectFactory(customer=self.project.customer)
        resource = self.make_platform_resource(project=sibling)

        response = self.create_order(
            self.fixture.admin,
            self.make_addon(scope="organization"),
            add_payload={"attributes": {"platform": [resource.uuid.hex]}},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not one this input accepts", str(response.data))

    def test_organization_owner_can_refer_to_any_project(self):
        sibling = structure_factories.ProjectFactory(customer=self.project.customer)
        resource = self.make_platform_resource(project=sibling)

        response = self.create_order(
            self.fixture.owner,
            self.make_addon(scope="organization"),
            add_payload={"attributes": {"platform": [resource.uuid.hex]}},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_settings_naming_another_providers_offering_are_not_honoured(self):
        # As after the offering moved to another provider, or an import.
        foreign = factories.OfferingFactory(state=OfferingStates.ACTIVE)
        resource = factories.ResourceFactory(
            offering=foreign, project=self.project, state=ResourceStates.OK
        )
        addon = self.make_addon()
        addon.options["options"]["platform"]["resource_reference_config"][
            "offering_uuids"
        ] = [foreign.uuid.hex]
        addon.save(update_fields=["options"])

        response = self.order(addon, [resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_resource_in_another_project_is_accepted_in_organization_scope(self):
        sibling = structure_factories.ProjectFactory(customer=self.project.customer)
        resource = self.make_platform_resource(project=sibling)

        response = self.order(
            self.make_addon(scope="organization"), [resource.uuid.hex]
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["attributes"]["platform"][0]["project_uuid"],
            sibling.uuid.hex,
        )

    def test_resource_of_another_organization_is_refused_in_organization_scope(
        self,
    ):
        resource = self.make_platform_resource(
            project=structure_factories.ProjectFactory()
        )

        response = self.order(
            self.make_addon(scope="organization"), [resource.uuid.hex]
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(ResourceStates.ERRED, ResourceStates.CREATING, ResourceStates.TERMINATED)
    def test_resource_in_a_state_not_allowed_is_refused(self, state):
        resource = self.make_platform_resource(state=state)

        response = self.order(self.make_addon(), [resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_configured_states_are_accepted(self):
        resource = self.make_platform_resource(state=ResourceStates.CREATING)

        response = self.order(
            self.make_addon(allowed_states=["OK", "Creating"]), [resource.uuid.hex]
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_more_resources_than_allowed_are_refused(self):
        first = self.make_platform_resource()
        second = self.make_platform_resource()

        response = self.order(self.make_addon(), [first.uuid.hex, second.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_several_resources_within_the_bounds_are_accepted(self):
        first = self.make_platform_resource()
        second = self.make_platform_resource()

        response = self.order(
            self.make_addon(min_count=2, max_count=3),
            [first.uuid.hex, second.uuid.hex],
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(response.data["attributes"]["platform"]), 2)


class ResourceReferenceApprovalTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.platform = factories.OfferingFactory(customer=self.fixture.customer)
        self.addon = factories.OfferingFactory(
            customer=self.fixture.customer,
            options={
                "order": ["platform"],
                "options": {"platform": reference_option([self.platform.uuid])},
            },
        )
        self.platform_resource = factories.ResourceFactory(
            offering=self.platform, project=self.project, state=ResourceStates.OK
        )
        self.client.force_authenticate(self.fixture.staff)

    def pending_order(self):
        return factories.OrderFactory(
            offering=self.addon,
            project=self.project,
            resource=factories.ResourceFactory(
                offering=self.addon, project=self.project
            ),
            state=OrderStates.PENDING_PROVIDER,
            attributes={
                "platform": option_references.check_resource_references(
                    self.addon.options["options"],
                    {"platform": [self.platform_resource.uuid.hex]},
                    self.project,
                )["platform"]
            },
        )

    def approve(self, order):
        return self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_provider"),
            {},
            format="json",
        )

    def test_order_with_its_resource_still_there_is_approved(self):
        order = self.pending_order()

        response = self.approve(order)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_imported_raw_reference_is_stored_described_on_approval(self):
        order = self.pending_order()
        order.attributes = {"platform": [self.platform_resource.uuid.hex]}
        order.save(update_fields=["attributes"])

        response = self.approve(order)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(
            cast(Any, order.attributes)["platform"][0]["name"],
            self.platform_resource.name,
        )

    def test_order_whose_resource_was_terminated_is_not_approved(self):
        order = self.pending_order()
        self.platform_resource.state = ResourceStates.TERMINATED
        self.platform_resource.save(update_fields=["state"])

        response = self.approve(order)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)


class ResourceReferenceResourceOptionTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.platform = factories.OfferingFactory(customer=self.fixture.customer)
        option = reference_option([self.platform.uuid])
        option["required"] = False
        self.addon = factories.OfferingFactory(
            customer=self.fixture.customer,
            resource_options={"order": ["platform"], "options": {"platform": option}},
        )
        self.resource = factories.ResourceFactory(
            offering=self.addon, project=self.project, state=ResourceStates.OK
        )
        self.client.force_authenticate(self.fixture.staff)

    def update(self, value):
        return self.client.post(
            factories.ResourceFactory.get_url(self.resource, "update_options"),
            {"options": {"platform": value}},
            format="json",
        )

    def test_resource_of_the_resources_project_is_stored_described(self):
        platform_resource = factories.ResourceFactory(
            offering=self.platform, project=self.project, state=ResourceStates.OK
        )

        response = self.update([platform_resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.resource.refresh_from_db()
        self.assertEqual(
            present(self.resource.options)["platform"][0]["name"],
            platform_resource.name,
        )

    def test_resource_of_another_project_is_refused(self):
        platform_resource = factories.ResourceFactory(
            offering=self.platform, state=ResourceStates.OK
        )

        response = self.update([platform_resource.uuid.hex])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unchanged_reference_to_a_resource_in_another_state_is_kept(self):
        platform_resource = factories.ResourceFactory(
            offering=self.platform, project=self.project, state=ResourceStates.OK
        )
        self.update([platform_resource.uuid.hex])
        self.resource.refresh_from_db()
        stored = present(self.resource.options)["platform"]
        platform_resource.state = ResourceStates.ERRED
        platform_resource.save(update_fields=["state"])

        response = self.update(stored)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.resource.refresh_from_db()
        self.assertEqual(present(self.resource.options)["platform"], stored)

    def test_forged_order_attribute_does_not_seed_the_resource_option(self):
        seeded = resource_options_from_attributes(
            self.addon,
            {"platform": [{"uuid": "a" * 32, "name": "forged"}]},
        )

        self.assertNotIn("platform", seeded)


class ResourceReferenceSettingsReadTest(test.APISimpleTestCase):
    def test_imported_settings_of_the_wrong_shape_do_not_break_orders(self):
        option = reference_option([])
        option["resource_reference_config"] = {"max_count": "3", "allowed_states": 5}
        values = validate_options(
            {"platform": option}, {"platform": ["a" * 32, "b" * 32]}
        )
        self.assertEqual(len(values["platform"]), 2)

        option["resource_reference_config"] = ["not", "a", "dict"]
        with self.assertRaises(ValidationError):
            validate_options({"platform": option}, {"platform": ["a" * 32, "b" * 32]})


class ResourceReferenceCallTest(test.APITestCase):
    def test_a_call_cannot_request_a_reference(self):
        platform = factories.OfferingFactory()
        option = reference_option([platform.uuid])
        offering = factories.OfferingFactory(
            options={"order": ["platform"], "options": {"platform": option}}
        )

        with self.assertRaises(ValidationError) as cm:
            normalize_option_values({"name": "x"}, offering)

        self.assertIn("cannot be requested through a call", str(cm.exception.detail))

    def test_a_call_cannot_give_an_optional_reference_either(self):
        platform = factories.OfferingFactory()
        option = copy.deepcopy(reference_option([platform.uuid]))
        option["required"] = False
        offering = factories.OfferingFactory(
            options={"order": ["platform"], "options": {"platform": option}}
        )

        with self.assertRaises(ValidationError) as cm:
            normalize_option_values({"platform": ["a" * 32]}, offering)

        self.assertIn("cannot be requested through a call", str(cm.exception.detail))

    def test_an_optional_reference_left_empty_is_accepted(self):
        platform = factories.OfferingFactory()
        option = copy.deepcopy(reference_option([platform.uuid]))
        option["required"] = False
        offering = factories.OfferingFactory(
            options={
                "order": ["platform", "name"],
                "options": {
                    "platform": option,
                    "name": {"type": "string", "label": "Name"},
                },
            }
        )

        self.assertEqual(
            normalize_option_values({"name": "x"}, offering), {"name": "x"}
        )


class ResourceReferenceTicketTest(test.APISimpleTestCase):
    def test_references_are_listed_with_their_names(self):
        text = option_references.format_resource_reference_option(
            "Platform",
            [
                {
                    "uuid": "a" * 32,
                    "name": "prod",
                    "offering_name": "Platform B",
                    "project_name": "Web",
                }
            ],
        )

        self.assertEqual(
            text, f"Platform:\n- prod (Platform B, project Web) {'a' * 32}"
        )
