import copy
import os
import tempfile
from typing import Any, cast
from unittest import mock
from uuid import UUID

import yaml
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from rest_framework import exceptions as rf_exceptions
from rest_framework import test

from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import dependents, models
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    REMOTE_OFFERING,
    SITE_AGENT_OFFERING,
    BillingTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.tests.test_catalog_services import (
    dependent_refusing,
)
from waldur_mastermind.marketplace.tests.test_derived_limits import (
    DATABASE_OPTIONS,
    PAIRED_RESOURCE_OPTIONS,
)
from waldur_mastermind.policy import models as policy_models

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
                    "billing_type": BillingTypes.USAGE.value,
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
            side_effect=lambda change, obj, user=None: (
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
            side_effect=lambda change, obj, user=None: (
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


class ExistingOfferingChecksTest(CatalogueTestCase):
    """A load changes an existing offering only as the catalog API would."""

    def setUp(self):
        super().setUp()
        self.load([make_entry()])
        self.plan = self.offering().plans.get()

    def use_plan(self):
        factories.ResourceFactory(offering=self.offering(), plan=self.plan)

    def changed_entry(self, change):
        entry = make_entry()
        change(entry["document"])
        return entry

    def test_a_new_unit_of_a_plan_in_use_is_refused(self):
        self.use_plan()

        def change(document):
            document["plans"][0]["unit"] = "day"

        output = self.load([self.changed_entry(change)])

        self.assertIn("1 errors", output)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.unit, "month")

    def test_archiving_a_plan_is_refused_while_a_dependent_forbids_it(self):
        def change(document):
            document["plans"][0]["archived"] = True

        with dependent_refusing(dependents.Changes.PLAN_ARCHIVED):
            output = self.load([self.changed_entry(change)])

        self.assertIn("1 errors", output)
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.archived)

    def test_a_new_price_of_a_plan_in_use_applies_from_the_next_period(self):
        self.use_plan()

        def change(document):
            document["plans"][0]["components"][0]["price"] = 0.75

        output = self.load([self.changed_entry(change)])

        price = self.plan.components.get()
        self.assertEqual(price.price, 0.5)
        self.assertEqual(price.future_price, 0.75)
        self.assertIn("applies from the next billing period", output)

    def test_a_new_price_of_an_unused_plan_applies_at_once(self):
        def change(document):
            document["plans"][0]["components"][0]["price"] = 0.75

        self.load([self.changed_entry(change)])

        self.assertEqual(self.plan.components.get().price, 0.75)

    def test_a_basic_offering_becomes_a_site_agent_one(self):
        def change(document):
            document["offering"]["type"] = SITE_AGENT_OFFERING

        self.load([self.changed_entry(change)])

        self.assertEqual(self.offering().type, SITE_AGENT_OFFERING)

    def test_a_type_that_is_not_swappable_is_refused(self):
        def change(document):
            document["offering"]["type"] = "Marketplace.Script"

        output = self.load([self.changed_entry(change)])

        self.assertIn("cannot be swapped to", output)
        self.assertEqual(self.offering().type, BASIC_OFFERING)

    def price_entry(self, **price):
        def change(document):
            row = {"component_type": "cpu", **price}
            document["plans"][0]["components"] = [row]

        return self.changed_entry(change)

    def set_prices(self, price, future_price):
        self.plan.components.update(price=price, future_price=future_price)

    def assert_prices(self, price, future_price):
        row = self.plan.components.get()
        self.assertEqual((row.price, row.future_price), (price, future_price))

    def test_a_future_price_already_in_effect_does_not_hide_a_new_price(self):
        # copy_future_price_to_current_price leaves the future price set.
        self.use_plan()
        self.set_prices(7, 7)

        output = self.load([self.price_entry(price=10, future_price=None)])

        self.assert_prices(7, 10)
        self.assertIn("applies from the next billing period", output)

    def test_a_file_written_before_its_future_price_took_effect_changes_nothing(self):
        self.use_plan()
        self.set_prices(7, 7)

        output = self.load([self.price_entry(price=5, future_price=7)])

        self.assert_prices(7, 7)
        self.assertNotIn("applies from the next billing period", output)

    def test_a_price_set_back_before_it_took_effect_is_kept(self):
        self.use_plan()
        self.set_prices(5, 7)

        self.load([self.price_entry(price=5)])

        self.assert_prices(5, 5)

    def test_a_new_price_of_an_unused_plan_drops_an_old_future_price(self):
        self.set_prices(7, 7)

        self.load([self.price_entry(price=10)])

        self.assert_prices(10, None)

    def test_a_new_price_row_of_a_plan_in_use_is_not_billed_at_once(self):
        self.use_plan()
        self.plan.components.all().delete()

        self.load([self.price_entry(price=3)])

        self.assert_prices(0, 3)

    def test_an_archived_plan_is_not_brought_back(self):
        self.plan.archived = True
        self.plan.save(update_fields=["archived"])

        def change(document):
            document["plans"][0]["archived"] = False

        output = self.load([self.changed_entry(change)])

        self.plan.refresh_from_db()
        self.assertTrue(self.plan.archived)
        self.assertIn("is archived, and stays so", output)

    def load_terms(self, *terms):
        def change(document):
            document["terms_of_service"] = list(terms)

        return self.load([self.changed_entry(change)], "--force")

    def terms(self):
        return list(
            self.offering()
            .terms_of_service_configs.order_by("id")
            .values_list("terms_of_service", "is_active")
        )

    def test_unversioned_terms_of_service_keep_one_row(self):
        self.load_terms({"terms_of_service": "Be nice.", "is_active": True})
        self.load_terms({"terms_of_service": "Be nice.", "is_active": True})

        self.assertEqual(self.terms(), [("Be nice.", True)])

    def test_new_unversioned_terms_keep_the_text_users_accepted(self):
        self.load_terms({"terms_of_service": "Be nice.", "is_active": True})
        self.load_terms({"terms_of_service": "Be nicer.", "is_active": True})

        self.assertEqual(self.terms(), [("Be nice.", False), ("Be nicer.", True)])

    def test_older_terms_of_the_same_version_do_not_replace_the_active_ones(self):
        for version in ("", "1.0"):
            with self.subTest(version=version):
                self.offering().terms_of_service_configs.all().delete()
                current = {
                    "terms_of_service": "New",
                    "is_active": True,
                    "version": version,
                }
                older = {**current, "terms_of_service": "Old", "is_active": False}

                # Twice: into an offering without terms, and onto its own.
                self.load_terms(current, older)
                self.load_terms(current, older)

                self.assertEqual(self.terms(), [("New", True), ("Old", False)])

    def test_reconsent_is_not_turned_on_for_existing_terms(self):
        terms = {"terms_of_service": "Be nice.", "is_active": True, "version": "1"}
        self.load_terms(terms)

        output = self.load_terms({**terms, "requires_reconsent": True})

        self.assertFalse(
            self.offering().terms_of_service_configs.get().requires_reconsent
        )
        self.assertIn("give them a new version", output)


class CatalogueLoadChecksTest(CatalogueTestCase):
    """The checks on the offering and its organization run for a load too;
    those on the caller do not."""

    def setUp(self):
        super().setUp()
        self.load([make_entry()])

    def changed_entry(self, **offering):
        entry = make_entry()
        entry["document"]["offering"].update(offering)
        return entry

    def test_the_file_changes_billable_and_shared(self):
        self.load([self.changed_entry(billable=False, shared=False)])

        offering = self.offering()
        self.assertFalse(offering.billable)
        self.assertFalse(offering.shared)

    def test_a_blocked_or_archived_organization_is_refused(self):
        customer = self.offering().customer
        for field in ("blocked", "archived"):
            with self.subTest(field=field):
                setattr(customer, field, True)
                customer.save()

                output = self.load([self.changed_entry(description="Changed")])

                self.assertIn(f"{field.capitalize()} organization", output)
                self.assertEqual(self.offering().description, "Batch compute")
                setattr(customer, field, False)
                customer.save()

    def test_components_and_plans_of_a_child_offering_are_refused(self):
        offering = self.offering()
        offering.parent = factories.OfferingFactory(customer=offering.customer)
        offering.save()
        for section, change in (
            ("components", {"name": "Renamed"}),
            ("plans", {"unit": "day"}),
        ):
            with self.subTest(section=section):
                entry = make_entry()
                entry["document"][section][0].update(change)

                output = self.load([entry])

                self.assertIn("is a child offering", output)
        self.assertEqual(self.offering().components.get().name, "CPU")
        self.assertEqual(self.offering().plans.get().unit, "month")

        # What the child has already is not written again.
        output = self.load([self.changed_entry(description="Changed")])

        self.assertIn("0 errors", output)
        self.assertEqual(self.offering().description, "Changed")

    def test_a_remote_offering_keeps_what_its_source_sets(self):
        models.Offering.objects.filter(uuid=UUID_1).update(
            type=REMOTE_OFFERING, plugin_options={"kept": True}
        )
        entry = self.changed_entry(
            type=REMOTE_OFFERING,
            name="Renamed",
            description="Changed",
            options={"order": [], "options": {"a": {"type": "string", "label": "A"}}},
            vendor_details="Ours",
        )
        document = entry["document"]
        document["plugin_options"] = {"auto_approve_remote_orders": True}
        document["components"][0]["name"] = "Renamed"
        document["plans"][0]["components"][0]["price"] = 9

        output = self.load([entry])

        self.assertIn("0 errors", output)
        self.assertIn("Not imported: description, name", output)
        self.assertIn("Not imported: options", output)
        self.assertIn("Not imported: plugin_options", output)
        self.assertIn("components were not imported", output)
        self.assertIn("plans were not imported", output)
        offering = self.offering()
        self.assertEqual(offering.name, "Compute")
        self.assertEqual(offering.description, "Batch compute")
        self.assertEqual(offering.plugin_options, {"kept": True})
        self.assertFalse(offering.options.get("options"))
        self.assertEqual(offering.components.get().name, "CPU")
        self.assertEqual(offering.plans.get().components.get().price, 0.5)
        # Its source does not set this one.
        self.assertEqual(offering.vendor_details, "Ours")

    def test_a_remote_offering_takes_the_options_this_waldur_sets(self):
        models.Offering.objects.filter(uuid=UUID_1).update(
            type=REMOTE_OFFERING,
            plugin_options={"enable_resource_limit_change_requests": False, "kept": 1},
        )
        entry = self.changed_entry(type=REMOTE_OFFERING)
        entry["document"]["plugin_options"] = {
            "enable_resource_limit_change_requests": True
        }

        output = self.load([entry])

        self.assertNotIn("Not imported", output)
        self.assertEqual(
            self.offering().plugin_options,
            {"enable_resource_limit_change_requests": True, "kept": 1},
        )

    def test_a_prepaid_remote_offering_takes_no_end_date_requests(self):
        models.Offering.objects.filter(uuid=UUID_1).update(type=REMOTE_OFFERING)
        self.offering().components.update(
            billing_type=BillingTypes.ONE_TIME, is_prepaid=True
        )
        entry = self.changed_entry(type=REMOTE_OFFERING)
        entry["document"]["plugin_options"] = {
            "enable_resource_end_date_change_requests": True
        }

        output = self.load([entry])

        self.assertIn("Prepaid offerings extend through renewal", output)
        self.assertEqual(self.offering().plugin_options, {})

    def test_an_unchanged_remote_offering_gives_no_warning(self):
        models.Offering.objects.filter(uuid=UUID_1).update(
            type=REMOTE_OFFERING,
            description="R & D",
            plugin_options={"auto_approve_remote_orders": True},
        )
        # A plan the remote replaced by one of the same name.
        factories.PlanFactory(offering=self.offering(), name="Default", archived=True)
        exported = catalog_services.export_offering_catalogue([self.offering()])

        output = self.load(exported, "--force")

        self.assertIn("1 updated", output)
        self.assertNotIn("ot imported", output)

        # A change is reported, as is one that cannot be read.
        for section, change in (
            ("components", {"name": "Renamed"}),
            ("components", {"type": ["cpu"]}),
            ("components", {"max_value": "many"}),
            ("components", {"unit_factor": float("inf")}),
            ("plans", {"components": 5}),
            ("plans", {"unit": "day"}),
            ("plans", {"components": [{"component_type": "cpu", "price": 9}]}),
        ):
            with self.subTest(section=section, change=change):
                entry = copy.deepcopy(exported)
                entry[0]["document"][section][0].update(change)

                output = self.load(entry, "--force")

                self.assertIn(f"The {section} were not imported", output)

    def test_an_account_scope_left_out_is_kept(self):
        models.Offering.objects.filter(uuid=UUID_1).update(
            plugin_options={"account_scope": "offering"}
        )
        entry = self.changed_entry()
        entry["document"]["plugin_options"] = {}

        output = self.load([entry], "--force")

        self.assertIn("keeps its own", output)
        self.assertEqual(self.offering().plugin_options, {"account_scope": "offering"})

    def load_paired_options(self):
        entry = self.changed_entry(options=copy.deepcopy(DATABASE_OPTIONS))
        entry["document"]["resource_options"] = copy.deepcopy(PAIRED_RESOURCE_OPTIONS)
        self.load([entry])
        return entry

    def test_an_option_the_limits_of_a_resource_need_is_not_removed(self):
        entry = self.load_paired_options()
        offering = self.offering()
        stored = offering.resource_options
        resource = factories.ResourceFactory(
            offering=offering,
            state=ResourceStates.OK,
            attributes={"storage": 200},
            options={"storage": 300},
        )
        entry["document"]["resource_options"] = {"order": [], "options": {}}

        output = self.load([entry])

        self.assertIn("cannot be removed or re-paired", output)
        self.assertEqual(self.offering().resource_options, stored)

        # The value ordered is the value held, so nothing depends on it.
        resource.options = {"storage": 200}
        resource.save()
        output = self.load([entry])

        self.assertIn("0 errors", output)
        self.assertEqual(self.offering().resource_options["options"], {})

    def test_resource_options_follow_the_order_options(self):
        entry = self.load_paired_options()
        option = entry["document"]["offering"]["options"]["options"]["storage"]
        option["max"] = 9000

        self.load([entry])

        paired = self.offering().resource_options["options"]["storage"]
        self.assertEqual(paired["max"], 9000)

    def test_resources_get_the_values_of_a_new_paired_option(self):
        entry = self.changed_entry(options=copy.deepcopy(DATABASE_OPTIONS))
        self.load([entry])
        with mock.patch(
            "waldur_mastermind.marketplace.catalog.services.importing"
            ".domain_events.publish"
        ) as publish:
            self.load([entry], "--force")
            publish.assert_not_called()
            entry["document"]["resource_options"] = copy.deepcopy(
                PAIRED_RESOURCE_OPTIONS
            )
            self.load([entry])

        event = publish.call_args.args[0]
        self.assertIsInstance(event, catalog_events.OfferingResourceOptionsChanged)
        self.assertEqual(event.offering, self.offering())

    def test_cleaned_html_does_not_count_as_a_change(self):
        entry = self.changed_entry(description="<p>A & B</p><script>x()</script>")
        entry["document"]["plans"][0]["description"] = "<b>C & D</b><script></script>"
        self.load([entry])
        plan = self.offering().plans.get()
        self.assertEqual(self.offering().description, "<p>A & B</p>")
        self.assertEqual(plan.description, "<b>C & D</b>")

        output = self.load([entry])
        self.assertIn("1 unchanged", output)

        # Nor does its export, loaded back over it.
        exported = catalog_services.export_offering_catalogue([self.offering()])
        self.load(exported, "--force")
        self.assertEqual(self.offering().description, "<p>A & B</p>")


class ArchivedOfferingTest(CatalogueTestCase):
    """An archived offering, a merge's source among them, stays archived."""

    def setUp(self):
        super().setUp()
        self.load([make_entry()])
        catalog_services.change_offering_state(
            offering=self.offering(), action="archive", actor=cast(Any, None)
        )

    def test_a_listed_archived_offering_is_left_alone_with_a_warning(self):
        output = self.load([make_entry()], "--force")

        offering = self.offering()
        self.assertEqual(offering.state, States.ARCHIVED)
        self.assertIn("is archived, so it is left as it is", output)
        self.assertIn("0 errors", output)

    def test_an_offering_listed_as_archived_is_unchanged(self):
        output = self.load([make_entry(state="archived")])

        self.assertEqual(self.offering().state, States.ARCHIVED)
        self.assertIn("1 unchanged", output)
        self.assertNotIn("is archived, so", output)

    def test_one_moved_to_draft_is_loaded_again(self):
        catalog_services.change_offering_state(
            offering=self.offering(), action="draft", actor=cast(Any, None)
        )

        self.load([make_entry()], "--force")

        self.assertEqual(self.offering().state, States.ACTIVE)

    def test_an_import_onto_an_archived_offering_is_refused(self):
        offering = self.offering()
        with self.assertRaises(rf_exceptions.ValidationError):
            catalog_services.import_offering_document(
                import_data=make_entry()["document"],
                params={
                    "customer": offering.customer,
                    "category": offering.category,
                    "offering_uuid": UUID_1,
                    "overwrite_existing": True,
                },
                actor=catalog_services.OfferingActor.system(None),
            )


class ExportAgentConfigurationTest(TestCase):
    def test_only_a_site_agent_offering_exports_its_agent_configuration(self):
        basic = factories.OfferingFactory(
            type=BASIC_OFFERING, agent_configuration={"left": "over"}
        )
        agent = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING, agent_configuration={"backend": "slurm"}
        )

        entries = {
            entry["uuid"]: entry["document"]
            for entry in catalog_services.export_offering_catalogue([basic, agent])
        }

        self.assertNotIn("agent_configuration", entries[basic.uuid.hex])
        self.assertEqual(
            entries[agent.uuid.hex]["agent_configuration"], {"backend": "slurm"}
        )


class ImportOntoExistingOfferingTest(TestCase):
    """What the API import, which does not keep the state, is refused."""

    def setUp(self):
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=States.ACTIVE
        )
        factories.ServiceProviderFactory(customer=self.offering.customer)

    def import_document(self, **params):
        return catalog_services.import_offering_document(
            import_data={
                "offering": {"name": self.offering.name, "type": BASIC_OFFERING}
            },
            params={
                "customer": self.offering.customer,
                "category": self.offering.category,
                "overwrite_existing": True,
                **params,
            },
            actor=catalog_services.OfferingActor.system(None),
        )

    def test_it_is_not_withdrawn_while_a_dependent_forbids_it(self):
        with (
            dependent_refusing(dependents.Changes.OFFERING_WITHDRAWN),
            self.assertRaises(dependents.DependentsConflict),
        ):
            self.import_document()

        self.offering.refresh_from_db()
        self.assertEqual(self.offering.state, States.ACTIVE)

    def test_the_project_must_be_the_organizations_own(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            self.import_document(project=structure_factories.ProjectFactory())

        own = structure_factories.ProjectFactory(customer=self.offering.customer)
        self.assertEqual(self.import_document(project=own).offering.project, own)


POLICY_SECTION = "slurm_periodic_usage_policy"
PROVIDER_UUID = "f3000000000000000000000000000101"
SERVICE_PROVIDER_UUID = "f3000000000000000000000000000102"
CATEGORY_UUID = "f3000000000000000000000000000103"

NODE_HOURS_POLICY = {
    "actions": "notify_organization_owners,request_slurm_resource_pausing",
    "apply_to_all": True,
    "limit_type": "GrpTRESMins",
    "grace_ratio": 0.3,
    "carryover_enabled": False,
    "component_limits_set": [{"type": "node", "limit": 1000}],
}

AGENT_CONFIGURATION = {
    "order_processing_backend": "slurm",
    "membership_sync_backend": "slurm",
    "reporting_backend": "slurm",
    "username_management_backend": "base",
    "backend_settings": {
        "default_account": "root",
        "customer_prefix": "c-",
        "project_prefix": "p-",
        "allocation_prefix": "",
        "qos_default": "normal",
    },
    "event_settings": {
        "stomp_enabled": True,
        "stomp_ws_host": "waldur-queue",
        "stomp_ws_port": 15674,
        "stomp_ws_path": "/ws",
    },
}


def node_hours_entry(uuid=UUID_1, policy=None, **extra):
    """A site-agent offering of node hours, limited per month, as a
    deployment declares one of its clusters' offerings."""
    entry = make_entry(
        uuid=uuid,
        name="Node hours",
        provider={
            "uuid": PROVIDER_UUID,
            "name": "Emulator Site",
            "service_provider_uuid": SERVICE_PROVIDER_UUID,
        },
        category={"uuid": CATEGORY_UUID, "title": "HPC"},
        **extra,
    )
    document = entry["document"]
    document["offering"].update({"type": SITE_AGENT_OFFERING, "backend_id": "beta"})
    document["components"] = [
        {
            "type": "node",
            "name": "Node hours",
            "billing_type": BillingTypes.LIMIT.value,
            "limit_period": "month",
            "measured_unit": "node-hours",
            "unit_factor": 60,
        }
    ]
    document["plans"] = [
        {
            "name": "Standard",
            "unit": "month",
            "components": [{"component_type": "node", "price": 0}],
        }
    ]
    document["agent_configuration"] = copy.deepcopy(AGENT_CONFIGURATION)
    document[POLICY_SECTION] = copy.deepcopy(
        NODE_HOURS_POLICY if policy is None else policy
    )
    return entry


class CataloguePolicyTest(CatalogueTestCase):
    """An entry's SLURM periodic usage policy, in the format of offering
    templates."""

    def policy(self, uuid=UUID_1):
        return policy_models.SlurmPeriodicUsagePolicy.objects.get(
            scope=self.offering(uuid)
        )

    def limits(self, policy):
        return {
            limit.component.type: limit.limit
            for limit in policy.component_limits_set.all()
        }

    def test_creates_the_policy(self):
        output = self.load([node_hours_entry()])

        policy = self.policy()
        self.assertEqual(policy.grace_ratio, 0.3)
        self.assertEqual(policy.limit_type, "GrpTRESMins")
        self.assertTrue(policy.apply_to_all)
        self.assertEqual(
            set(policy.actions.split(",")),
            {"notify_organization_owners", "request_slurm_resource_pausing"},
        )
        self.assertEqual(self.limits(policy), {"node": 1000})
        self.assertIn("0 errors", output)

    def test_a_changed_section_updates_the_policy(self):
        self.load([node_hours_entry()])
        original = self.policy()

        self.load(
            [
                node_hours_entry(
                    policy={
                        **NODE_HOURS_POLICY,
                        "grace_ratio": 0.5,
                        "component_limits_set": [{"type": "node", "limit": 2000}],
                    }
                )
            ]
        )

        policy = self.policy()
        self.assertEqual(policy.pk, original.pk)
        self.assertEqual(policy.grace_ratio, 0.5)
        self.assertEqual(self.limits(policy), {"node": 2000})

    def test_a_document_without_the_section_leaves_the_policy_alone(self):
        self.load([node_hours_entry()])
        entry = node_hours_entry()
        del entry["document"][POLICY_SECTION]
        entry["document"]["offering"]["description"] = "Changed"

        self.load([entry])

        self.assertEqual(self.offering().description, "Changed")
        self.assertEqual(self.policy().grace_ratio, 0.3)

    def test_an_unchanged_entry_keeps_edits_made_since(self):
        self.load([node_hours_entry()])
        policy_models.SlurmPeriodicUsagePolicy.objects.filter(
            scope=self.offering()
        ).update(grace_ratio=0.9)

        self.load([node_hours_entry()])

        self.assertEqual(self.policy().grace_ratio, 0.9)

    def test_an_update_keeps_organization_groups_and_personal_actions(self):
        grouped = {**NODE_HOURS_POLICY, "apply_to_all": False}
        self.load([node_hours_entry(policy=grouped)])
        policy = self.policy()
        group = structure_factories.OrganizationGroupFactory()
        policy.organization_groups.add(group)
        policy.actions += ",notify_external_user"
        policy.options = {"notify_external_user": "pi@example.com"}
        policy.save()

        self.load([node_hours_entry(policy={**grouped, "grace_ratio": 0.4})])

        policy = self.policy()
        self.assertEqual(policy.grace_ratio, 0.4)
        self.assertIn("notify_external_user", policy.actions.split(","))
        self.assertEqual(policy.options, {"notify_external_user": "pi@example.com"})
        self.assertEqual(list(policy.organization_groups.all()), [group])

    def test_removing_an_action_lifts_what_it_held(self):
        self.load([node_hours_entry()])

        with (
            mock.patch(
                "waldur_mastermind.policy.serializers.lift_slurm_actions"
            ) as lift,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.load(
                [
                    node_hours_entry(
                        policy={
                            **NODE_HOURS_POLICY,
                            "actions": "notify_organization_owners",
                        }
                    )
                ]
            )

        self.assertEqual(self.policy().actions, "notify_organization_owners")
        lift.assert_called_once()
        self.assertEqual(lift.call_args.args[1], {"request_slurm_resource_pausing"})

    def test_a_load_by_a_user_logs_the_policy_change(self):
        structure_factories.UserFactory(username="deployer")
        self.load([node_hours_entry()], "--user", "deployer")

        with mock.patch(
            "waldur_mastermind.policy.policy_events.event_logger"
        ) as event_logger:
            self.load(
                [node_hours_entry(policy={**NODE_HOURS_POLICY, "grace_ratio": 0.4})],
                "--user",
                "deployer",
            )

        context = event_logger.emit.call_args.kwargs["event_context"]
        self.assertEqual(context["user"].username, "deployer")
        self.assertEqual(context["policy_changes"], "grace_ratio")

    def test_a_limit_on_a_component_the_offering_lacks_refuses_the_entry(self):
        output = self.load(
            [
                node_hours_entry(
                    policy={
                        **NODE_HOURS_POLICY,
                        "component_limits_set": [{"type": "gpu", "limit": 1}],
                    }
                )
            ]
        )

        self.assertIn(POLICY_SECTION, output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())
        self.assertFalse(policy_models.SlurmPeriodicUsagePolicy.objects.exists())

    def test_a_section_a_template_may_not_hold_refuses_the_entry(self):
        output = self.load(
            [node_hours_entry(policy={**NODE_HOURS_POLICY, "options": {"x": 1}})]
        )

        self.assertIn(POLICY_SECTION, output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_export_writes_the_policy_and_loads_back_unchanged(self):
        self.load([node_hours_entry()])

        entries = catalog_services.export_offering_catalogue(
            models.Offering.objects.all()
        )
        self.assertEqual(
            entries[0]["document"][POLICY_SECTION]["component_limits_set"],
            [{"type": "node", "limit": 1000}],
        )
        before = copy.deepcopy(entries)

        self.load(entries, "--force")

        self.assertEqual(policy_models.SlurmPeriodicUsagePolicy.objects.count(), 1)
        self.assertEqual(
            catalog_services.export_offering_catalogue(models.Offering.objects.all()),
            before,
        )

    def test_an_offering_without_a_policy_exports_no_section(self):
        self.load([make_entry()])

        entries = catalog_services.export_offering_catalogue(
            models.Offering.objects.all()
        )

        self.assertNotIn(POLICY_SECTION, entries[0]["document"])


class PinnedProviderAndCategoryTest(CatalogueTestCase):
    """A provider and a category pinned by uuid, created when absent, so a
    catalog loads on an empty database."""

    def test_a_provider_pinned_by_uuid_with_a_name_is_created(self):
        self.load([make_entry(provider={"uuid": PROVIDER_UUID, "name": "Site"})])

        customer = self.offering().customer
        self.assertEqual(customer.uuid.hex, PROVIDER_UUID)
        self.assertEqual(customer.name, "Site")
        self.assertTrue(customer.slug)
        self.assertTrue(
            models.ServiceProvider.objects.filter(customer=customer).exists()
        )

    def test_a_created_provider_takes_the_slug_given(self):
        self.load(
            [
                make_entry(
                    provider={"uuid": PROVIDER_UUID, "name": "Site", "slug": "site-x"}
                )
            ]
        )

        self.assertEqual(self.offering().customer.slug, "site-x")

    def test_the_created_service_provider_gets_the_uuid_given(self):
        self.load(
            [
                make_entry(
                    provider={
                        "uuid": PROVIDER_UUID,
                        "name": "Site",
                        "service_provider_uuid": SERVICE_PROVIDER_UUID,
                    }
                )
            ]
        )

        service_provider = models.ServiceProvider.objects.get(
            customer=self.offering().customer
        )
        self.assertEqual(service_provider.uuid.hex, SERVICE_PROVIDER_UUID)

    def test_an_existing_organization_pinned_by_uuid_is_not_renamed(self):
        customer = structure_factories.CustomerFactory(uuid=PROVIDER_UUID, name="Kept")

        self.load([make_entry(provider={"uuid": PROVIDER_UUID, "name": "Site"})])

        customer.refresh_from_db()
        self.assertEqual(self.offering().customer, customer)
        self.assertEqual(customer.name, "Kept")

    def test_a_service_provider_with_another_uuid_is_kept_with_a_warning(self):
        customer = structure_factories.CustomerFactory(uuid=PROVIDER_UUID)
        existing = factories.ServiceProviderFactory(customer=customer)

        output = self.load(
            [
                make_entry(
                    provider={
                        "uuid": PROVIDER_UUID,
                        "service_provider_uuid": SERVICE_PROVIDER_UUID,
                    }
                )
            ]
        )

        self.assertEqual(
            models.ServiceProvider.objects.get(customer=customer).uuid, existing.uuid
        )
        self.assertIn(existing.uuid.hex, output)
        self.assertTrue(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_a_service_provider_uuid_of_another_organization_is_refused(self):
        factories.ServiceProviderFactory(uuid=SERVICE_PROVIDER_UUID)

        output = self.load(
            [
                make_entry(
                    provider={
                        "uuid": PROVIDER_UUID,
                        "name": "Site",
                        "service_provider_uuid": SERVICE_PROVIDER_UUID,
                    }
                )
            ]
        )

        self.assertIn("service_provider_uuid", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())
        self.assertFalse(
            structure_models.Customer.objects.filter(uuid=PROVIDER_UUID).exists()
        )

    def test_a_category_pinned_by_uuid_is_created(self):
        self.load(
            [
                make_entry(
                    category={
                        "uuid": CATEGORY_UUID,
                        "title": "Clusters",
                        "description": "Batch",
                    }
                )
            ]
        )

        category = self.offering().category
        self.assertEqual(category.uuid.hex, CATEGORY_UUID)
        self.assertEqual(category.title, "Clusters")
        self.assertEqual(category.description, "Batch")

    def test_an_existing_category_pinned_by_uuid_is_used_as_it_is(self):
        category = factories.CategoryFactory(uuid=CATEGORY_UUID, title="Kept")

        self.load([make_entry(category={"uuid": CATEGORY_UUID, "title": "HPC"})])

        category.refresh_from_db()
        self.assertEqual(self.offering().category, category)
        self.assertEqual(category.title, "Kept")

    def test_a_category_pinned_by_uuid_is_found_when_its_title_is_shared(self):
        factories.CategoryFactory(title="HPC")
        factories.CategoryFactory(uuid=CATEGORY_UUID, title="HPC")

        self.load([make_entry(category={"uuid": CATEGORY_UUID, "title": "HPC"})])

        self.assertEqual(self.offering().category.uuid.hex, CATEGORY_UUID)

    def test_a_shared_title_suggests_pinning_the_category_by_uuid(self):
        factories.CategoryFactory(title="HPC")

        output = self.load([make_entry()])

        self.assertIn("several categories are titled HPC", output)
        self.assertIn("uuid", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_a_category_without_a_title_to_create_it_is_refused(self):
        output = self.load([make_entry(category={"uuid": CATEGORY_UUID})])

        self.assertIn("category", output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_export_pins_the_provider_and_category_by_uuid(self):
        self.load(
            [
                make_entry(
                    provider={
                        "uuid": PROVIDER_UUID,
                        "name": "Site",
                        "service_provider_uuid": SERVICE_PROVIDER_UUID,
                    },
                    category={"uuid": CATEGORY_UUID, "title": "Clusters"},
                )
            ]
        )

        entry = catalog_services.export_offering_catalogue(
            models.Offering.objects.all()
        )[0]

        self.assertEqual(entry["provider"]["uuid"], PROVIDER_UUID)
        self.assertEqual(entry["provider"]["name"], "Site")
        self.assertEqual(
            entry["provider"]["service_provider_uuid"], SERVICE_PROVIDER_UUID
        )
        self.assertEqual(
            entry["category"], {"uuid": CATEGORY_UUID, "title": "Clusters"}
        )


class SiteAgentClusterOnAnEmptyDatabaseTest(CatalogueTestCase, test.APITestCase):
    """The catalog alone sets up what a site agent's bootstrap file names:
    the service provider and the offerings with a backend ID."""

    def setUp(self):
        super().setUp()
        self.category.delete()

    def test_the_agent_is_served_the_offering_the_catalog_declares(self):
        output = self.load([node_hours_entry()])
        self.assertIn("1 created", output)

        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.get(
            reverse(
                "marketplace-service-provider-site-agent-config",
                kwargs={"uuid": SERVICE_PROVIDER_UUID},
            ),
            {"backend_id": "beta"},
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            [UUID(item["offering_uuid"]).hex for item in response.data], [UUID_1]
        )
        block = response.data[0]["offering"]
        self.assertEqual(block["backend_components"]["node"]["unit_factor"], 60)
        self.assertTrue(block["backend_settings"]["periodic_limits"]["enabled"])


COMPONENT_UUID = "f3000000000000000000000000000201"
PLAN_UUID = "f3000000000000000000000000000202"


def pinned_entry(**extra):
    entry = make_entry(**extra)
    entry["document"]["components"][0]["uuid"] = COMPONENT_UUID
    entry["document"]["plans"][0]["uuid"] = PLAN_UUID
    return entry


class PinnedComponentsAndPlansTest(CatalogueTestCase):
    """What a preset or a resource names by uuid keeps it from file to
    database: a component or plan the load creates gets the uuid given."""

    def test_components_and_plans_are_created_with_the_uuids_given(self):
        self.load([pinned_entry()])

        offering = self.offering()
        self.assertEqual(offering.components.get().uuid.hex, COMPONENT_UUID)
        self.assertEqual(offering.plans.get().uuid.hex, PLAN_UUID)

    def test_existing_ones_keep_their_uuids(self):
        self.load([make_entry()])
        component = self.offering().components.get()
        plan = self.offering().plans.get()

        self.load([pinned_entry()])

        self.assertEqual(self.offering().components.get().uuid, component.uuid)
        self.assertEqual(self.offering().plans.get().uuid, plan.uuid)

    def test_a_uuid_another_offering_has_refuses_the_entry(self):
        factories.OfferingComponentFactory(uuid=COMPONENT_UUID)

        output = self.load([pinned_entry()])

        self.assertIn(COMPONENT_UUID, output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_a_plan_uuid_another_offering_has_refuses_the_entry(self):
        factories.PlanFactory(uuid=PLAN_UUID)

        output = self.load([pinned_entry()])

        self.assertIn(PLAN_UUID, output)
        self.assertFalse(models.Offering.objects.filter(uuid=UUID_1).exists())

    def test_export_writes_the_uuids(self):
        self.load([pinned_entry()])

        document = catalog_services.export_offering_catalogue(
            models.Offering.objects.all()
        )[0]["document"]

        self.assertEqual(document["components"][0]["uuid"], COMPONENT_UUID)
        self.assertEqual(document["plans"][0]["uuid"], PLAN_UUID)

    def test_an_api_import_ignores_the_uuids(self):
        customer = structure_factories.CustomerFactory()
        factories.ServiceProviderFactory(customer=customer)
        document = pinned_entry()["document"]

        imported = catalog_services.import_offering_document(
            import_data=document,
            params={"customer": customer, "category": self.category},
            actor=catalog_services.OfferingActor.system(None),
        )

        offering = imported.offering
        self.assertNotEqual(offering.components.get().uuid.hex, COMPONENT_UUID)
        self.assertNotEqual(offering.plans.get().uuid.hex, PLAN_UUID)
