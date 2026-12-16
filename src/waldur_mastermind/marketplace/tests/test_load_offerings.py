import copy
import os
import tempfile
from unittest import mock

import yaml
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from rest_framework import test

from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import dependents, models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import BASIC_OFFERING, BillingTypes
from waldur_mastermind.marketplace.tests import factories, fixtures

States = models.Offering.States
UUID_1 = "f3000000000000000000000000000001"
UUID_2 = "f3000000000000000000000000000002"


def make_entry(uuid=UUID_1, name="Compute", **extra):
    entry = {
        "uuid": uuid,
        "provider": {"slug": "hpc-centre", "name": "HPC Centre"},
        "category": "HPC",
        "state": "active",
        "document": {
            "offering": {
                "name": name,
                "description": "Batch compute",
                "type": BASIC_OFFERING,
            },
            "components": [
                {
                    "type": "cpu",
                    "name": "CPU",
                    "billing_type": BillingTypes.USAGE,
                    "measured_unit": "hours",
                    "max_value": 1000,
                }
            ],
            "plans": [
                {
                    "name": "Default",
                    "unit": "month",
                    "components": [{"component_type": "cpu", "price": 0.5}],
                }
            ],
        },
    }
    entry.update(extra)
    return entry


class CatalogueTestCase(TestCase):
    def setUp(self):
        self.category = factories.CategoryFactory(title="HPC")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "offerings.yaml")

    def load(self, entries, *args):
        with open(self.path, "w") as catalogue:
            yaml.safe_dump(entries, catalogue)
        output = tempfile.SpooledTemporaryFile(mode="w+")
        call_command("load_offerings", self.path, *args, stdout=output)
        output.seek(0)
        return output.read()

    def offering(self, uuid=UUID_1):
        return models.Offering.objects.get(uuid=uuid)


class LoadOfferingsTest(CatalogueTestCase):
    def test_creates_the_offering_with_its_uuid_provider_and_state(self):
        self.load([make_entry()])

        offering = self.offering()
        self.assertEqual(offering.name, "Compute")
        self.assertEqual(offering.state, States.ACTIVE)
        self.assertEqual(offering.category, self.category)
        self.assertEqual(offering.customer.slug, "hpc-centre")
        self.assertTrue(
            models.ServiceProvider.objects.filter(customer=offering.customer).exists()
        )
        self.assertEqual(offering.components.get().type, "cpu")
        plan = offering.plans.get()
        self.assertEqual(plan.components.get().price, 0.5)
        self.assertEqual(offering.loaded_from.source, "offerings.yaml")

    def test_an_organization_with_the_slug_that_is_no_provider_is_refused(self):
        # Anyone who can have an organization named "HPC Centre" created gets
        # its slug; the file's offerings must not go to it.
        squatter = structure_factories.CustomerFactory(slug="hpc-centre")

        output = self.load([make_entry()])

        self.assertIn("is not a service provider", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())
        self.assertFalse(
            models.ServiceProvider.objects.filter(customer=squatter).exists()
        )

    def test_an_existing_service_provider_is_used_by_slug(self):
        customer = structure_factories.CustomerFactory(slug="hpc-centre")
        factories.ServiceProviderFactory(customer=customer)

        self.load([make_entry()])

        self.assertEqual(self.offering().customer, customer)

    def test_a_provider_pinned_by_uuid_is_made_a_service_provider(self):
        customer = structure_factories.CustomerFactory(slug="anything")

        self.load([make_entry(provider={"uuid": customer.uuid.hex})])

        self.assertEqual(self.offering().customer, customer)
        self.assertTrue(
            models.ServiceProvider.objects.filter(customer=customer).exists()
        )

    def test_an_unknown_provider_without_a_name_is_refused(self):
        entry = make_entry(provider="nobody")

        output = self.load([entry])

        self.assertIn("no organization has the slug nobody", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_loading_the_same_file_twice_changes_nothing(self):
        self.load([make_entry()])
        modified = self.offering().modified

        output = self.load([make_entry()])

        self.assertIn("0 created, 0 updated, 1 unchanged", output)
        self.assertEqual(self.offering().modified, modified)
        self.assertEqual(models.Offering.objects.count(), 1)
        self.assertEqual(models.Plan.objects.count(), 1)

    def test_a_changed_entry_keeps_the_state_it_does_not_name(self):
        self.load([make_entry()])
        entry = make_entry()
        del entry["state"]
        entry["document"]["offering"]["description"] = "Changed"

        self.load([entry])

        offering = self.offering()
        self.assertEqual(offering.description, "Changed")
        self.assertEqual(offering.state, States.ACTIVE)

    def test_state_moves_through_the_state_commands(self):
        self.load([make_entry()])

        self.load([make_entry(state="paused")])
        self.assertEqual(self.offering().state, States.PAUSED)

        self.load([make_entry(state="unavailable")])
        self.assertEqual(self.offering().state, States.UNAVAILABLE)

    def test_renaming_in_the_file_renames_the_offering(self):
        self.load([make_entry()])

        self.load([make_entry(name="Compute v2")])

        self.assertEqual(models.Offering.objects.count(), 1)
        self.assertEqual(self.offering().name, "Compute v2")

    def test_changing_the_category_moves_the_offering(self):
        self.load([make_entry()])
        storage = factories.CategoryFactory(title="Storage")

        self.load([make_entry(category="Storage")])

        self.assertEqual(self.offering().category, storage)

    def test_sections_not_managed_keep_their_edits(self):
        self.load([make_entry()])
        component = self.offering().components.get()
        component.name = "Edited in the UI"
        component.save()
        entry = make_entry(manage=["plans"])
        entry["document"]["offering"]["description"] = "Changed"

        self.load([entry])

        self.assertEqual(self.offering().components.get().name, "Edited in the UI")
        self.assertEqual(self.offering().description, "Changed")

    def test_unknown_section_in_manage_is_refused(self):
        output = self.load([make_entry(manage=["plans", "prices"])])

        self.assertIn("unknown sections prices", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_secret_options_are_never_loaded(self):
        entry = make_entry()
        entry["document"]["secret_options"] = {"api_url": "https://example.com"}

        output = self.load([entry])

        self.assertEqual(self.offering().secret_options, {})
        self.assertIn("secret options are never loaded", output)

    def test_a_bad_entry_is_rolled_back_and_the_others_load(self):
        bad = make_entry(uuid=UUID_2, name="Broken")
        bad["document"]["components"][0]["billing_type"] = "nonsense"

        output = self.load([bad, make_entry()])

        self.assertTrue(models.Offering.objects.filter(uuid=UUID_1).exists())
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_2).exists())
        self.assertIn("1 errors", output)

    def test_strict_fails_on_a_bad_entry(self):
        bad = make_entry()
        bad["document"]["components"][0]["billing_type"] = "nonsense"

        with self.assertRaises(CommandError):
            self.load([bad], "--strict")

    def test_dry_run_writes_nothing(self):
        output = self.load([make_entry()], "--dry-run")

        self.assertIn("1 created", output)
        self.assertFalse(models.Offering.objects.exists())
        self.assertFalse(models.LoadedOffering.objects.exists())

    def test_unreadable_file_is_an_error(self):
        with open(self.path, "w") as catalogue:
            catalogue.write("- uuid: [unclosed")

        with self.assertRaises(CommandError):
            call_command("load_offerings", self.path, stdout=mock.MagicMock())

    def test_offering_of_another_catalogue_file_is_refused(self):
        self.load([make_entry()])

        output = self.load([make_entry(name="Other")], "--source", "other.yaml")

        self.assertIn("loaded from another catalog file", output)
        self.assertEqual(self.offering().name, "Compute")

    def test_a_component_change_refused_by_its_dependents_is_refused(self):
        self.load([make_entry()])
        entry = make_entry()
        entry["document"]["components"][0]["max_value"] = 10
        refusal = dependents.Dependent("Calls grant more.", blocks_staff=True)

        with mock.patch.object(
            dependents,
            "dependents",
            side_effect=lambda change, obj: (
                [refusal] if change == dependents.Changes.COMPONENT_CHANGED else []
            ),
        ):
            output = self.load([entry])

        self.assertIn("Calls grant more.", output)
        self.assertEqual(self.offering().components.get().max_value, 1000)

    def test_export_loads_back_unchanged(self):
        self.load([make_entry()])
        entries = catalog_services.export_offering_catalogue(
            models.Offering.objects.all()
        )
        before = copy.deepcopy(entries)

        self.load(entries, "--force")

        self.assertEqual(models.Offering.objects.count(), 1)
        self.assertEqual(models.Plan.objects.count(), 1)
        self.assertEqual(models.OfferingComponent.objects.count(), 1)
        self.assertEqual(
            catalog_services.export_offering_catalogue(models.Offering.objects.all()),
            before,
        )

    def test_export_command_writes_the_loaded_offerings(self):
        self.load([make_entry()])
        output = os.path.join(self.directory.name, "export.yaml")

        call_command(
            "export_offerings",
            "--source",
            "offerings.yaml",
            "-o",
            output,
            stderr=mock.MagicMock(),
        )

        with open(output) as exported:
            entries = yaml.safe_load(exported)
        self.assertEqual([entry["uuid"] for entry in entries], [UUID_1])
        self.assertEqual(entries[0]["state"], "active")
        self.assertNotIn("secret_options", entries[0]["document"])


class RemovedOfferingsTest(CatalogueTestCase):
    def setUp(self):
        super().setUp()
        self.load([make_entry(), make_entry(uuid=UUID_2, name="Storage")])

    def test_removed_offering_is_reported_and_left_by_default(self):
        output = self.load([make_entry()])

        self.assertIn("Removed from the file, left as it is: Storage", output)
        self.assertEqual(self.offering(UUID_2).state, States.ACTIVE)

    def test_prune_archive_archives_and_keeps_resources(self):
        resource = factories.ResourceFactory(offering=self.offering(UUID_2))

        self.load([make_entry()], "--prune", "archive")

        self.assertEqual(self.offering(UUID_2).state, States.ARCHIVED)
        resource.refresh_from_db()
        self.assertNotEqual(resource.state, models.Resource.States.TERMINATED)
        self.assertFalse(
            models.LoadedOffering.objects.filter(offering__uuid=UUID_2).exists()
        )

    def test_prune_delete_deletes_an_offering_no_resource_used(self):
        self.load([make_entry()], "--prune", "delete")

        self.assertFalse(models.Offering.objects.filter(uuid=UUID_2).exists())

    def test_prune_delete_archives_an_offering_with_resources(self):
        factories.ResourceFactory(
            offering=self.offering(UUID_2), state=models.Resource.States.TERMINATED
        )

        self.load([make_entry()], "--prune", "delete")

        self.assertEqual(self.offering(UUID_2).state, States.ARCHIVED)

    def test_another_spelling_of_the_uuid_is_the_same_offering(self):
        for spelling in (f"urn:uuid:{UUID_2}", "{%s}" % UUID_2, UUID_2.upper()):
            self.load(
                [make_entry(), make_entry(uuid=spelling, name="Storage")],
                "--prune",
                "delete",
            )

            self.assertEqual(self.offering(UUID_2).state, States.ACTIVE, spelling)

    def test_a_uuid_both_absent_and_listed_is_kept(self):
        output = self.load(
            [
                make_entry(),
                {"uuid": UUID_2, "state": "absent"},
                make_entry(uuid=UUID_2, name="Storage"),
            ],
            "--prune",
            "archive",
        )

        self.assertIn("is listed twice", output)
        self.assertEqual(self.offering(UUID_2).state, States.ACTIVE)

    def test_prune_delete_archives_when_the_deletion_is_refused(self):
        refusal = dependents.Dependent("A call requests it.", blocks_staff=True)

        with mock.patch.object(
            dependents,
            "dependents",
            side_effect=lambda change, obj: (
                [refusal] if change == dependents.Changes.OFFERING_DELETED else []
            ),
        ):
            output = self.load([make_entry()], "--prune", "delete")

        self.assertEqual(self.offering(UUID_2).state, States.ARCHIVED)
        self.assertIn("archived, not deleted: ", output)
        self.assertFalse(
            models.LoadedOffering.objects.filter(offering__uuid=UUID_2).exists()
        )

    def test_absent_entry_is_removed(self):
        self.load(
            [make_entry(), {"uuid": UUID_2, "state": "absent"}], "--prune", "archive"
        )

        self.assertEqual(self.offering(UUID_2).state, States.ARCHIVED)

    def test_offerings_not_loaded_from_the_file_are_never_removed(self):
        other = factories.OfferingFactory(state=States.ACTIVE)

        output = self.load(
            [
                make_entry(),
                make_entry(uuid=UUID_2, name="Storage"),
                {"uuid": other.uuid.hex, "state": "absent"},
            ],
            "--prune",
            "delete",
        )

        other.refresh_from_db()
        self.assertEqual(other.state, States.ACTIVE)
        self.assertIn("was not loaded from this catalog file", output)

    def test_empty_file_removes_nothing_without_allow_empty(self):
        output = self.load([], "--prune", "delete")

        self.assertEqual(models.Offering.objects.count(), 2)
        self.assertIn("the catalog file is empty", output)

        self.load([], "--prune", "delete", "--allow-empty")

        self.assertFalse(models.Offering.objects.exists())

    def test_an_entry_without_a_uuid_stops_removal(self):
        output = self.load(
            [make_entry(), {"provider": "hpc-centre"}], "--prune", "archive"
        )

        self.assertEqual(self.offering(UUID_2).state, States.ACTIVE)
        self.assertIn("Nothing was removed", output)

    def test_prune_from_the_environment(self):
        with mock.patch.dict(os.environ, {"WALDUR_OFFERINGS_PRUNE": "archive"}):
            self.load([make_entry()])

        self.assertEqual(self.offering(UUID_2).state, States.ARCHIVED)

    def test_unknown_prune_mode_from_the_environment_is_refused(self):
        with mock.patch.dict(os.environ, {"WALDUR_OFFERINGS_PRUNE": "purge"}):
            with self.assertRaises(CommandError):
                self.load([make_entry()])

        self.assertEqual(self.offering(UUID_2).state, States.ACTIVE)

    def test_provider_is_not_duplicated(self):
        self.assertEqual(
            structure_models.Customer.objects.filter(slug="hpc-centre").count(), 1
        )


class ApiImportIgnoresCatalogueParametersTest(test.APITestCase):
    """``offering_uuid`` and ``keep_state`` are the loader's: an API caller
    passing them still imports by name, as a draft."""

    def test_api_import_ignores_offering_uuid_and_keep_state(self):
        fixture = fixtures.MarketplaceFixture()
        offering = fixture.offering
        models.ServiceProvider.objects.get_or_create(customer=offering.customer)
        category = factories.CategoryFactory(title="HPC")
        offering.category = category
        offering.state = States.ACTIVE
        offering.save()
        other = factories.OfferingFactory(state=States.ACTIVE)
        self.client.force_authenticate(fixture.staff)
        document = {"offering": {"name": offering.name, "description": "New"}}

        response = self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "offering_data": yaml.safe_dump(document),
                "customer": offering.customer.uuid.hex,
                "category": "HPC",
                "overwrite_existing": True,
                "offering_uuid": other.uuid.hex,
                "keep_state": True,
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        offering.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(offering.description, "New")
        self.assertEqual(offering.state, States.DRAFT)
        self.assertNotEqual(other.description, "New")
        self.assertEqual(other.state, States.ACTIVE)


class SystemImportTest(TestCase):
    def test_system_actor_imports_without_a_request(self):
        category = factories.CategoryFactory(title="HPC")
        customer = structure_factories.CustomerFactory()
        factories.ServiceProviderFactory(customer=customer)
        entry = make_entry()

        imported = catalog_services.import_offering_document(
            import_data=entry["document"],
            params={
                "customer": customer,
                "category": category,
                "offering_uuid": UUID_1,
                "overwrite_existing": True,
                "keep_state": True,
                "import_plugin_options": True,
            },
            actor=catalog_services.OfferingActor.system(None),
        )

        self.assertTrue(imported.created)
        self.assertEqual(imported.offering.uuid.hex, UUID_1)
        self.assertEqual(imported.offering.state, States.DRAFT)
