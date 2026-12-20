from django.test import SimpleTestCase

from waldur_core.core import events as domain_events
from waldur_core.quotas import handlers as quotas_handlers
from waldur_core.structure import events as structure_events
from waldur_core.structure import handlers as structure_handlers
from waldur_mastermind.infosystem import handlers as infosystem_handlers
from waldur_mastermind.invoices import handlers as invoices_handlers
from waldur_mastermind.marketplace.catalog import handlers as catalog_handlers
from waldur_mastermind.marketplace_openstack import handlers as openstack_handlers
from waldur_mastermind.marketplace_rancher import handlers as rancher_handlers
from waldur_mastermind.marketplace_site_agent import handlers as site_agent_handlers

T = domain_events.Tier


class StructureEventSubscriptionsTest(SimpleTestCase):
    """Nothing at startup notices a missing subscription, so this does."""

    def tiers(self, event_type):
        return {s.handler: s.tier for s in domain_events.subscriptions(event_type)}

    def test_rows_that_follow_a_project_move_change_with_it(self):
        # Quotas, invoice items, offerings and infosystem environments hold or
        # fall with the move; only the site agent's messages wait for commit.
        expected = {
            quotas_handlers.projects_customer_has_been_changed: T.IN_TRANSACTION,
            invoices_handlers.projects_customer_has_been_changed: T.IN_TRANSACTION,
            catalog_handlers.update_customer_of_offering_if_project_has_been_moved: (
                T.IN_TRANSACTION
            ),
            infosystem_handlers.retire_environments_of_moved_project: (
                T.IN_TRANSACTION
            ),
            site_agent_handlers.send_resource_messages_on_project_move: T.ON_COMMIT,
        }
        tiers = self.tiers(structure_events.ProjectMoved)
        for handler, tier in expected.items():
            with self.subTest(handler.__qualname__):
                self.assertEqual(tiers.get(handler), tier)

    def test_an_import_creates_its_marketplace_resource_in_the_transaction(self):
        # The marketplace importer reads the resource right after it publishes.
        tiers = self.tiers(structure_events.ResourceImported)
        for handler in (
            structure_handlers.log_resource_imported,
            openstack_handlers.create_marketplace_resource_for_imported_resources,
            openstack_handlers.import_instances_and_volumes_if_tenant_has_been_imported,
            rancher_handlers.create_marketplace_resource_for_imported_cluster,
        ):
            with self.subTest(handler.__qualname__):
                self.assertEqual(tiers.get(handler), T.IN_TRANSACTION)
