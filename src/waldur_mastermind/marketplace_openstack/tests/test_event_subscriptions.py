from django.test import SimpleTestCase

from waldur_core.core import events as domain_events
from waldur_mastermind.marketplace_openstack import handlers
from waldur_openstack import events as openstack_events

T = domain_events.Tier


class OpenStackEventSubscriptionsTest(SimpleTestCase):
    def tier(self, event_type, handler):
        tiers = {s.handler: s.tier for s in domain_events.subscriptions(event_type)}
        return tiers.get(handler)

    def test_marketplace_rows_follow_a_pull_in_the_transaction(self):
        # They ran at once as signal receivers, and a failure failed the pull;
        # the creation task also needs the offering categories that
        # import_instances_and_volumes_when_tenant_is_pulled makes before it
        # goes on to create the offerings.
        expected = {
            openstack_events.TenantPulled: (
                handlers.import_instances_and_volumes_when_tenant_is_pulled
            ),
            openstack_events.TenantQuotasPulled: (
                handlers.import_usage_on_tenant_quotas_pulled
            ),
            openstack_events.TenantMissingInBackend: (
                handlers.tenant_does_not_exist_in_backend
            ),
            openstack_events.VolumePulled: handlers.synchronize_volume_metadata_on_pull,
        }
        for event_type, handler in expected.items():
            with self.subTest(event_type.__name__):
                self.assertEqual(self.tier(event_type, handler), T.IN_TRANSACTION)

    def test_importing_new_resources_is_queued_on_commit(self):
        self.assertEqual(
            self.tier(
                openstack_events.TenantResourcesPulled,
                handlers.import_new_instances_and_volumes_on_tenant_resources_pulled,
            ),
            T.ON_COMMIT,
        )
