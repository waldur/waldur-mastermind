import copy
from importlib import import_module

import yaml
from django.apps import apps
from django.test import TestCase
from django.urls import reverse
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import enums, models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.catalog.options.option_order import (
    normalize_options_order,
)
from waldur_mastermind.marketplace.tests import factories

migration = import_module(
    "waldur_mastermind.marketplace.migrations.0345_normalize_offering_options_order"
)

FIELDS = {
    "name": {"type": "string", "label": "Name"},
    "size": {"type": "integer", "label": "Size"},
    "zone": {"type": "string", "label": "Zone"},
}


def options_with_order(order):
    return {"order": order, "options": copy.deepcopy(FIELDS)}


class NormalizeOptionsOrderTest(TestCase):
    def test_consistent_options_are_returned_as_they_are(self):
        options = options_with_order(["size", "name", "zone"])
        self.assertIs(normalize_options_order(options), options)

    def test_repeated_key_keeps_its_first_place(self):
        self.assertEqual(
            normalize_options_order(
                options_with_order(["size", "name", "size", "zone"])
            )["order"],
            ["size", "name", "zone"],
        )

    def test_key_naming_no_option_is_dropped(self):
        self.assertEqual(
            normalize_options_order(
                options_with_order(["size", "gone", "name", "zone"])
            )["order"],
            ["size", "name", "zone"],
        )

    def test_missing_options_follow_sorted_by_key(self):
        self.assertEqual(
            normalize_options_order(options_with_order(["size"]))["order"],
            ["size", "name", "zone"],
        )

    def test_missing_option_follows_the_option_its_rule_depends_on(self):
        options = {
            "order": ["name"],
            "options": {
                "name": {"type": "string", "label": "Name"},
                "a_detail": {
                    "type": "string",
                    "label": "Detail",
                    "visible_if": {"field": "z_toggle", "values": [True]},
                },
                "z_toggle": {"type": "boolean", "label": "Toggle"},
            },
        }
        self.assertEqual(
            normalize_options_order(options)["order"],
            ["name", "z_toggle", "a_detail"],
        )

    def test_rule_on_a_key_inside_an_option_counts_as_its_parent(self):
        options = {
            "order": [],
            "options": {
                "a_class": {
                    "type": "string",
                    "label": "Storage class",
                    "visible_if": {"field": "k8s.install_longhorn", "values": [True]},
                },
                "k8s": {"type": "k8s_cluster_config", "label": "Cluster"},
            },
        }
        self.assertEqual(normalize_options_order(options)["order"], ["k8s", "a_class"])

    def test_rule_cycle_does_not_loop(self):
        options = {
            "order": [],
            "options": {
                "a": {
                    "type": "boolean",
                    "label": "A",
                    "visible_if": {"field": "b", "values": [True]},
                },
                "b": {
                    "type": "boolean",
                    "label": "B",
                    "visible_if": {"field": "a", "values": [True]},
                },
            },
        }
        self.assertEqual(sorted(normalize_options_order(options)["order"]), ["a", "b"])

    def test_missing_order_lists_every_option(self):
        self.assertEqual(
            normalize_options_order({"options": copy.deepcopy(FIELDS)})["order"],
            ["name", "size", "zone"],
        )

    def test_other_keys_are_kept(self):
        options = {**options_with_order(["zone"]), "extra": 1}
        self.assertEqual(normalize_options_order(options)["extra"], 1)

    def test_values_that_are_not_options_objects_are_returned_as_they_are(self):
        for value in (None, {}, [], "text", {"form": "data"}, {"options": []}):
            self.assertEqual(normalize_options_order(value), value)

    def test_input_is_not_changed(self):
        options = options_with_order(["size", "size"])
        normalize_options_order(options)
        self.assertEqual(options["order"], ["size", "size"])


class NormalizeOfferingOptionsTest(TestCase):
    def test_both_option_fields_are_normalized_and_the_rest_kept(self):
        data = {
            "name": "VM",
            "options": {"order": ["a", "a", "gone"], "options": {"a": {}}},
            "resource_options": {"order": [], "options": {"b": {}}},
        }
        self.assertEqual(
            catalog_services.normalize_offering_options(data),
            {
                "name": "VM",
                "options": {"order": ["a"], "options": {"a": {}}},
                "resource_options": {"order": ["b"], "options": {"b": {}}},
            },
        )

    def test_missing_fields_are_not_added(self):
        self.assertEqual(
            catalog_services.normalize_offering_options({"name": "VM"}),
            {"name": "VM"},
        )


class OfferingOptionsOrderApiTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        factories.ServiceProviderFactory(customer=self.customer)
        self.client.force_authenticate(self.fixture.staff)
        self.offering = factories.OfferingFactory(
            customer=self.customer, type=enums.SUPPORT_OFFERING
        )

    def test_order_is_normalized_on_create(self):
        response = self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": "offering",
                "category": factories.CategoryFactory.get_url(),
                "customer": structure_factories.CustomerFactory.get_url(self.customer),
                "type": enums.SUPPORT_OFFERING,
                "options": options_with_order(["size", "size", "gone"]),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(uuid=response.data["uuid"])
        self.assertEqual(offering.options["order"], ["size", "name", "zone"])

    def test_order_is_normalized_on_update_options(self):
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_options"),
            {"options": options_with_order(["zone", "gone", "zone"])},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.options["order"], ["zone", "name", "size"])

    def test_order_is_normalized_on_update_resource_options(self):
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_resource_options"),
            {"resource_options": options_with_order(["name"])},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.resource_options["order"], ["name", "size", "zone"]
        )

    def test_rule_on_an_option_missing_from_order_is_checked_after_it(self):
        # The parent is appended after its dependent, which the rule forbids.
        options = options_with_order(["size", "name"])
        options["options"]["toggle"] = {"type": "boolean", "label": "Toggle"}
        options["options"]["name"] = {
            "type": "string",
            "label": "Name",
            "visible_if": {"field": "toggle", "values": [True]},
        }
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_options"),
            {"options": options},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OfferingOptionsOrderImportTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        factories.ServiceProviderFactory(customer=self.customer)
        self.category = factories.CategoryFactory(title="Order Category")
        self.client.force_authenticate(self.fixture.staff)

    def test_imported_order_is_normalized(self):
        import_data = {
            "offering": {
                "name": "Imported",
                "type": enums.SUPPORT_OFFERING,
                "state": "Draft",
                "category_name": self.category.title,
                "options": options_with_order(["zone", "zone", "gone"]),
            },
            "resource_options": options_with_order([]),
        }
        response = self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "offering_data": yaml.safe_dump(import_data),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        offering = models.Offering.objects.get(name="Imported")
        self.assertEqual(offering.options["order"], ["zone", "name", "size"])
        self.assertEqual(offering.resource_options["order"], ["name", "size", "zone"])


class NormalizeOptionsOrderMigrationTest(TestCase):
    def test_repeated_and_unknown_keys_are_removed(self):
        offering = factories.OfferingFactory(
            options=options_with_order(["size", "size", "name", "zone"]),
            resource_options=options_with_order(["gone", "zone", "name", "size"]),
        )
        migration.forwards(apps, None)
        offering.refresh_from_db()
        self.assertEqual(offering.options["order"], ["size", "name", "zone"])
        self.assertEqual(offering.resource_options["order"], ["zone", "name", "size"])

    def test_options_missing_from_order_stay_hidden(self):
        # Adding them could put a new required input in front of customers.
        offering = factories.OfferingFactory(
            options=options_with_order(["size", "size"]),
        )
        migration.forwards(apps, None)
        offering.refresh_from_db()
        self.assertEqual(offering.options["order"], ["size"])

    def test_consistent_offerings_are_not_rewritten(self):
        consistent = options_with_order(["zone"])
        offering = factories.OfferingFactory(
            options=consistent, resource_options={"form": "data"}
        )
        modified = offering.modified
        migration.forwards(apps, None)
        offering.refresh_from_db()
        self.assertEqual(offering.options, consistent)
        self.assertEqual(offering.resource_options, {"form": "data"})
        self.assertEqual(offering.modified, modified)
