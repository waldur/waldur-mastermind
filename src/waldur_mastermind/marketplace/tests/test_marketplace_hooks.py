from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from celery import current_app as celery_app
from django.apps import apps
from django.contrib import messages
from django.core.management import get_commands
from django.db.models import signals
from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import exceptions as rf_exceptions
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.core import events as domain_events
from waldur_core.core import mixins as core_mixins
from waldur_core.core import signals as core_signals
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import serializers as structure_serializers
from waldur_freeipa import handlers as freeipa_handlers
from waldur_freeipa import models as freeipa_models
from waldur_mastermind import marketplace_openstack
from waldur_mastermind.analytics import handlers as analytics_handlers
from waldur_mastermind.billing import serializers as billing_serializers
from waldur_mastermind.billing.serializers import NestedPriceEstimateSerializer
from waldur_mastermind.chat.validation import presets as chat_presets
from waldur_mastermind.demo_presets import DemoPresetManager
from waldur_mastermind.demo_presets.manifest import DEFAULT_PERMISSIONS_PATHS
from waldur_mastermind.invoices import billing as invoices_billing
from waldur_mastermind.invoices import billing_usage as invoices_billing_usage
from waldur_mastermind.invoices import checks as invoices_checks
from waldur_mastermind.invoices import handlers as invoices_handlers
from waldur_mastermind.invoices import hooks as invoices_hooks
from waldur_mastermind.invoices import marketplace_hooks as invoices_marketplace_hooks
from waldur_mastermind.invoices import serializers as invoices_serializers
from waldur_mastermind.invoices import signals as invoices_signals
from waldur_mastermind.marketplace import admin as marketplace_admin
from waldur_mastermind.marketplace import checks as marketplace_checks
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace import provider_offerings
from waldur_mastermind.marketplace import signals as marketplace_signals
from waldur_mastermind.marketplace.accounts import handlers as accounts_handlers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    provider_consumer_serializers as resources_provider_consumer_serializers,
)
from waldur_mastermind.marketplace.resources import serializers as resources_serializers
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.site_agent import agent_configuration
from waldur_mastermind.marketplace.site_agent import handlers as site_agent_handlers
from waldur_mastermind.marketplace.stats import views as stats_views
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import serializers as usage_serializers
from waldur_mastermind.marketplace_openstack import (
    executors as marketplace_openstack_executors,
)
from waldur_mastermind.marketplace_rancher import const as rancher_const
from waldur_mastermind.marketplace_site_agent import config_builder
from waldur_mastermind.marketplace_site_agent import (
    handlers as site_agent_module_handlers,
)
from waldur_mastermind.marketplace_site_agent import utils as site_agent_utils
from waldur_mastermind.notifications import maintenance_handlers
from waldur_mastermind.notifications import models as notifications_models
from waldur_mastermind.notifications import serializers as notifications_serializers
from waldur_mastermind.policy import handlers as policy_handlers
from waldur_mastermind.policy import rebill_helpers as policy_rebill_helpers
from waldur_mastermind.promotions import handlers as promotions_handlers
from waldur_mastermind.promotions import models as promotions_models
from waldur_mastermind.proposal import filters as proposal_filters
from waldur_mastermind.proposal import managers as proposal_managers
from waldur_mastermind.proposal import models as proposal_models
from waldur_mastermind.proposal import serializers as proposal_serializers
from waldur_mastermind.support import handlers as support_handlers
from waldur_pid import mixins as pid_mixins
from waldur_pid import utils as pid_utils


class DemoPresetsExtractionTest(SimpleTestCase):
    def test_management_commands_registered_under_demo_presets(self):
        commands = get_commands()
        for command_name in (
            "demo_presets",
            "export_structure",
            "import_structure",
            "cleanup_structure",
        ):
            self.assertEqual(
                commands.get(command_name),
                "waldur_mastermind.demo_presets",
            )

    def test_demo_preset_urls_preserved(self):
        self.assertEqual(
            reverse("marketplace-demo-preset-list-presets"),
            "/api/marketplace-demo-presets/list/",
        )
        self.assertEqual(
            reverse("demo-preset-status"),
            "/api/demo-preset-status/",
        )

    def test_builtin_presets_and_permissions_paths_resolve(self):
        self.assertTrue(
            (DemoPresetManager.PRESETS_DIR / "minimal_quickstart.json").exists()
        )
        self.assertTrue(any(path.exists() for path in DEFAULT_PERMISSIONS_PATHS))
        self.assertEqual(
            DemoPresetManager.get_preset_path("minimal_quickstart"),
            DemoPresetManager.PRESETS_DIR / "minimal_quickstart.json",
        )

    def test_chat_preset_resolver_delegates_and_respects_patches(self):
        self.assertEqual(
            chat_presets.DemoPresetManager.get_preset_path("minimal_quickstart"),
            DemoPresetManager.PRESETS_DIR / "minimal_quickstart.json",
        )
        sentinel = DemoPresetManager.PRESETS_DIR / "patched.json"
        with mock.patch.object(
            DemoPresetManager, "get_preset_path", return_value=sentinel
        ) as patched:
            self.assertEqual(
                chat_presets.DemoPresetManager.get_preset_path("minimal_quickstart"),
                sentinel,
            )
            patched.assert_called_once_with("minimal_quickstart")

    def test_chat_preset_resolver_returns_none_when_unregistered(self):
        with mock.patch.object(chat_presets, "_preset_path_resolver", None):
            self.assertIsNone(
                chat_presets.DemoPresetManager.get_preset_path("minimal_quickstart")
            )
            self.assertFalse(chat_presets.is_preset_loaded("minimal_quickstart"))

    def test_celery_task_name_preserved(self):
        from waldur_mastermind.demo_presets.tasks import load_demo_preset

        self.assertEqual(
            load_demo_preset.name,
            "waldur_mastermind.marketplace.load_demo_preset",
        )


class MarketplaceHooksWiringTest(SimpleTestCase):
    def test_rancher_deployment_mode_constants_reexported(self):
        self.assertEqual(
            rancher_const.DEPLOYMENT_MODE_MANAGED,
            marketplace_enums.DEPLOYMENT_MODE_MANAGED,
        )
        self.assertEqual(
            rancher_const.DEPLOYMENT_MODE_SELF_MANAGED,
            marketplace_enums.DEPLOYMENT_MODE_SELF_MANAGED,
        )

    def test_support_unresolved_tickets_counter_delegates_and_falls_back(self):
        sentinel_qs = object()
        with mock.patch.object(
            support_handlers, "count_unresolved_tickets_for_resources", return_value=7
        ) as patched:
            self.assertEqual(marketplace_hooks.count_unresolved_tickets(sentinel_qs), 7)
            patched.assert_called_once_with(sentinel_qs)

        with marketplace_hooks.unresolved_tickets_counter.override(None):
            self.assertEqual(marketplace_hooks.count_unresolved_tickets(None), 0)

    def test_analytics_quota_history_provider_delegates_and_falls_back(self):
        entries = [(object(), "active_users_count", 3, date(2026, 1, 1))]
        with (
            mock.patch.object(analytics_handlers, "record_daily_quotas") as record_mock,
            mock.patch.object(
                analytics_handlers,
                "get_daily_quota_history",
                return_value=[{"date": date(2026, 1, 1), "usage": 3}],
            ) as history_mock,
        ):
            marketplace_hooks.record_daily_quotas(entries)
            record_mock.assert_called_once_with(entries)
            scope = object()
            self.assertEqual(
                marketplace_hooks.get_daily_quota_history(scope, "active_users_count"),
                [{"date": date(2026, 1, 1), "usage": 3}],
            )
            history_mock.assert_called_once_with(scope, "active_users_count")

        with marketplace_hooks.quota_history.override(None):
            marketplace_hooks.record_daily_quotas([])
            self.assertEqual(
                marketplace_hooks.get_daily_quota_history(None, "nc_resource_count"),
                [],
            )

    def test_billing_pre_serializer_fields(self):
        factory = APIRequestFactory()
        only_estimate_req = Request(factory.get("/?field=billing_price_estimate"))
        only_uuid_req = Request(factory.get("/?field=uuid"))

        for serializer_cls in (
            resources_provider_consumer_serializers.MarketplaceProviderCustomerProjectSerializer,
            resources_provider_consumer_serializers.MarketplaceProviderCustomerSerializer,
            catalog_serializers.ProviderOfferingSerializer,
        ):
            serializer = serializer_cls()
            self.assertIn("billing_price_estimate", serializer.fields)
            annotation = getattr(
                serializer_cls.get_billing_price_estimate,
                "_spectacular_annotation",
                {},
            )
            self.assertIs(annotation.get("field"), NestedPriceEstimateSerializer)

            # RestrictedSerializerMixin filters after AugmentedSerializerMixin adds fields
            self.assertEqual(
                list(serializer_cls(context={"request": only_estimate_req}).fields),
                ["billing_price_estimate"],
            )
            self.assertEqual(
                list(serializer_cls(context={"request": only_uuid_req}).fields),
                ["uuid"],
            )

            sentinel_obj = object()
            sentinel_resources = [object()]
            if serializer_cls is catalog_serializers.ProviderOfferingSerializer:
                # catalog knows no resources: billing finds the offering's.
                resources_patch = mock.patch.object(
                    billing_serializers,
                    "get_offering_resources",
                    return_value=sentinel_resources,
                )
            else:
                resources_patch = mock.patch.object(
                    serializer, "get_resources", return_value=sentinel_resources
                )
            with (
                resources_patch as get_resources_mock,
                mock.patch(
                    "waldur_mastermind.invoices.utils.get_billing_price_estimate_for_resources",
                    return_value={"total": 42},
                ) as estimate_mock,
            ):
                self.assertEqual(
                    serializer.get_billing_price_estimate(sentinel_obj), {"total": 42}
                )
                get_resources_mock.assert_called_once_with(sentinel_obj)
                estimate_mock.assert_called_once_with(sentinel_resources)

    def test_every_installed_provider_app_registers_its_hooks(self):
        # A misspelt app name would read as "not installed" and skip its check.
        for slot in (*marketplace_hooks.SLOTS, *invoices_hooks.SLOTS):
            self.assertTrue(apps.is_installed(slot.providing_app), slot)

        self.assertEqual(marketplace_hooks.missing_providers(), [])
        self.assertEqual(invoices_hooks.missing_providers(), [])
        self.assertEqual(marketplace_checks.marketplace_hooks_registered(None), [])
        self.assertEqual(invoices_checks.invoices_hooks_registered(None), [])

    def test_check_fails_when_installed_app_did_not_register(self):
        with marketplace_hooks.invoices_billing.override(None):
            errors = marketplace_checks.marketplace_hooks_registered(None)
        self.assertEqual(
            [(e.id, e.msg) for e in errors],
            [
                (
                    "waldur.marketplace.E001",
                    "Marketplace hook 'invoices_billing' is not registered "
                    "although waldur_mastermind.invoices is installed.",
                )
            ],
        )

        with invoices_hooks.policy.override(None):
            errors = invoices_checks.invoices_hooks_registered(None)
        self.assertEqual([e.id for e in errors], ["waldur.invoices.E001"])

    def test_check_allows_missing_provider_when_app_not_installed(self):
        with (
            marketplace_hooks.pid_actions.override(None),
            mock.patch.object(
                apps, "is_installed", side_effect=lambda app: app != "waldur_pid"
            ),
        ):
            self.assertEqual(marketplace_hooks.missing_providers(), [])

    def test_promotions_provider_delegates_and_falls_back(self):
        resource = object()
        provider_obj = object()
        today = date(2026, 1, 1)
        with (
            mock.patch.object(
                promotions_handlers, "create_discounted_resource_on_activation"
            ) as activate_mock,
            mock.patch.object(
                promotions_models.Campaign,
                "get_discount_for_resource",
                return_value=("camp", Decimal("5.00")),
            ) as discount_mock,
            mock.patch.object(
                promotions_handlers, "count_active_campaigns", return_value=2
            ) as count_mock,
        ):
            invoices_hooks.create_discounted_resource_on_activation(resource)
            activate_mock.assert_called_once_with(resource)
            self.assertEqual(
                invoices_hooks.get_discount_for_resource(
                    resource, 2026, 1, Decimal("10.00")
                ),
                ("camp", Decimal("5.00")),
            )
            discount_mock.assert_called_once_with(resource, 2026, 1, Decimal("10.00"))
            self.assertEqual(
                marketplace_hooks.count_active_campaigns(provider_obj, today), 2
            )
            count_mock.assert_called_once_with(provider_obj, today)

        with invoices_hooks.promotions.override(None):
            invoices_hooks.create_discounted_resource_on_activation(None)
            self.assertEqual(
                invoices_hooks.get_discount_for_resource(
                    None, 2026, 1, Decimal("10.00")
                ),
                (None, Decimal("10.00")),
            )
        with marketplace_hooks.active_campaigns_counter.override(None):
            self.assertEqual(marketplace_hooks.count_active_campaigns(None, today), 0)

    def test_freeipa_username_resolver_delegates_and_signal_connected(self):
        user = object()
        with mock.patch.object(
            freeipa_handlers, "resolve_freeipa_username", return_value="ipa-user"
        ) as patched:
            self.assertEqual(
                accounts_utils.create_username_from_freeipa_profile(user),
                "ipa-user",
            )
            patched.assert_called_once_with(user)

        with marketplace_hooks.freeipa_username_resolver.override(None):
            self.assertEqual(
                accounts_utils.create_username_from_freeipa_profile(user),
                "",
            )

        receivers = signals.post_save._live_receivers(freeipa_models.Profile)[0]
        self.assertIn(
            freeipa_handlers.update_offering_user_username_after_freeipa_profile_update,
            receivers,
        )

    def test_notifications_maintenance_fk_and_signals(self):
        field = marketplace_models.MaintenanceAnnouncement._meta.get_field(
            "admin_announcement"
        )
        self.assertIs(field.related_model, notifications_models.AdminAnnouncement)

        post_save_receivers = signals.post_save._live_receivers(
            marketplace_models.MaintenanceAnnouncement
        )[0]
        self.assertIn(
            maintenance_handlers.manage_maintenance_admin_announcements,
            post_save_receivers,
        )

        serializer_receivers = core_signals.pre_serializer_fields._live_receivers(
            notifications_serializers.AdminAnnouncementSerializer
        )[0]
        self.assertIn(
            maintenance_handlers.add_maintenance_fields_to_admin_announcement_serializer,
            serializer_receivers,
        )

    def test_pid_mixin_url_and_actions_provider(self):
        self.assertIs(pid_mixins.DataciteMixin, core_mixins.DataciteMixin)
        self.assertTrue(
            issubclass(marketplace_models.Offering, core_mixins.DataciteMixin)
        )
        self.assertEqual(
            reverse("marketplace-offering-referral-list"),
            "/api/marketplace-offering-referrals/",
        )
        provider = marketplace_hooks.pid_actions.get()
        self.assertIsNotNone(provider)

        offering = object()
        with (
            mock.patch.object(pid_utils, "create_doi") as create_mock,
            mock.patch.object(pid_utils, "update_doi") as update_mock,
        ):
            provider.create_doi(offering)
            provider.update_doi(offering)
            create_mock.assert_called_once_with(offering)
            update_mock.assert_called_once_with(offering)

        offering_admin = marketplace_admin.OfferingAdmin(
            marketplace_models.Offering, mock.MagicMock()
        )
        request = mock.MagicMock()
        for action_name in (
            "datacite_registration",
            "datacite_update",
            "link_doi_with_collection",
            "offering_referrals_pull",
        ):
            queryset = mock.MagicMock()
            with (
                marketplace_hooks.pid_actions.override(None),
                mock.patch.object(offering_admin, "message_user") as message_user,
            ):
                getattr(offering_admin, action_name)(request, queryset)
                message_user.assert_called_once()
                self.assertEqual(message_user.call_args.args[2], messages.WARNING)
                queryset.filter.assert_not_called()
                queryset.exclude.assert_not_called()

    def test_openstack_constants_mb_components_admin_and_reports(self):
        self.assertEqual(
            marketplace_openstack.CORES_TYPE, marketplace_enums.OPENSTACK_CORES_TYPE
        )
        self.assertEqual(
            marketplace_openstack.RAM_TYPE, marketplace_enums.OPENSTACK_RAM_TYPE
        )
        self.assertEqual(
            marketplace_openstack.STORAGE_TYPE, marketplace_enums.OPENSTACK_STORAGE_TYPE
        )
        self.assertEqual(
            marketplace_openstack.INSTANCE_METRIC_KEYS,
            marketplace_enums.INSTANCE_METRIC_KEYS,
        )
        self.assertEqual(
            marketplace_openstack.VOLUME_METRIC_KEYS,
            marketplace_enums.VOLUME_METRIC_KEYS,
        )
        self.assertEqual(
            marketplace_hooks.get_mb_component_types(),
            marketplace_openstack.get_mb_component_types(),
        )
        with marketplace_hooks.mb_component_types_provider.override(None):
            self.assertEqual(marketplace_hooks.get_mb_component_types(), frozenset())

        admin_provider = marketplace_hooks.openstack_admin.get()
        self.assertIsNotNone(admin_provider)
        self.assertIs(
            admin_provider.get_restore_limits_executor(),
            marketplace_openstack_executors.RestoreTenantLimitsExecutor,
        )

        resource_admin = marketplace_admin.ResourceAdmin(
            marketplace_models.Resource, mock.MagicMock()
        )
        request = mock.MagicMock()
        with (
            marketplace_hooks.openstack_admin.override(None),
            mock.patch.object(resource_admin, "message_user") as message_user,
        ):
            resource_admin.restore_limits.execute(
                resource_admin, request, mock.MagicMock()
            )
            message_user.assert_called_once()
            self.assertEqual(message_user.call_args.args[2], messages.WARNING)

        with (
            marketplace_hooks.openstack_admin.override(None),
            mock.patch.object(resource_admin, "message_user") as message_user,
        ):
            response = resource_admin.create_resources_for_lost_instances_and_volumes(
                request
            )
            message_user.assert_called_once()
            self.assertEqual(message_user.call_args.args[2], messages.WARNING)
            self.assertEqual(response.status_code, 302)

        self.assertIsNotNone(marketplace_hooks.openstack_instance_report.get())
        stats_view = stats_views.StatsViewSet()
        factory = APIRequestFactory()
        with marketplace_hooks.openstack_instance_report.override(None):
            list_resp = stats_view.openstack_instances(Request(factory.get("/")))
            self.assertEqual(list_resp.status_code, 200)
            self.assertEqual(list_resp.data, [])
            agg_resp = stats_view.openstack_instances_aggregate(
                Request(factory.get("/?group_by=flavor_name"))
            )
            self.assertEqual(agg_resp.status_code, 200)
            self.assertEqual(agg_resp.data, [])

    def test_site_agent_configuration_and_provider(self):
        self.assertTrue(agent_configuration.CATALOGUE_PATH.exists())

        sentinel_resource = object()
        with mock.patch.object(
            site_agent_utils, "push_resource_update_message"
        ) as push_mock:
            marketplace_signals.resource_grace_period_changed.send(
                sender=resources_models.Resource,
                resource=sentinel_resource,
                event_type="marketplace_resource_grace_period_started",
            )
            push_mock.assert_called_once_with(sentinel_resource)

        provider = marketplace_hooks.site_agent.get()
        self.assertIsNotNone(provider)
        sentinel_offering = mock.MagicMock(type=marketplace_enums.SITE_AGENT_OFFERING)
        with mock.patch.object(
            config_builder, "offering_agent_config", return_value={"offerings": []}
        ) as config_mock:
            self.assertEqual(
                provider.offering_agent_config(sentinel_offering), {"offerings": []}
            )
            config_mock.assert_called_once_with(sentinel_offering)

        offering_view = provider_offerings.ProviderOfferingViewSet()
        with (
            marketplace_hooks.site_agent.override(None),
            mock.patch.object(
                offering_view, "get_object", return_value=sentinel_offering
            ),
            self.assertRaises(rf_exceptions.APIException),
        ):
            offering_view.site_agent_config(mock.MagicMock())

    def test_policy_provider_delegates_and_falls_back(self):
        provider = invoices_hooks.policy.get()
        self.assertIsNotNone(provider)
        sentinel_usage = object()
        with (
            mock.patch.object(
                policy_handlers, "offering_usage_policy_trigger_handler"
            ) as offering_mock,
            mock.patch.object(
                policy_handlers, "slurm_periodic_usage_policy_trigger_handler"
            ) as slurm_mock,
            mock.patch.object(
                policy_handlers, "customer_component_usage_policy_trigger_handler"
            ) as customer_mock,
        ):
            invoices_signals.component_usage_billed.send(
                sender=usage_models.ComponentUsage, usage=sentinel_usage, created=True
            )
            for handler_mock in (offering_mock, slurm_mock, customer_mock):
                handler_mock.assert_called_once_with(
                    sender=usage_models.ComponentUsage,
                    instance=sentinel_usage,
                    created=True,
                )

        sentinel_resource = object()
        with (
            mock.patch.object(
                policy_rebill_helpers,
                "snapshot_estimated_cost_policies",
                return_value=[],
            ) as snap_mock,
            mock.patch.object(
                policy_rebill_helpers,
                "get_policy_scope_label",
                return_value="Project",
            ) as label_mock,
            mock.patch.object(
                policy_rebill_helpers,
                "preview_policy_action_resources",
                return_value=(True, []),
            ) as preview_mock,
        ):
            self.assertEqual(
                provider.snapshot_estimated_cost_policies(sentinel_resource), []
            )
            snap_mock.assert_called_once_with(sentinel_resource)
            self.assertEqual(
                provider.get_policy_scope_label(sentinel_resource), "Project"
            )
            label_mock.assert_called_once_with(sentinel_resource)
            self.assertEqual(
                provider.preview_policy_action_resources(
                    sentinel_resource, "pause", {}, True
                ),
                (True, []),
            )
            preview_mock.assert_called_once_with(sentinel_resource, "pause", {}, True)

        with marketplace_hooks.policy.override(None):
            self.assertFalse(marketplace_hooks.has_slurm_periodic_policy(object()))

    def test_policy_reevaluates_restricted_resource_when_limits_updated(self):
        restricted = mock.MagicMock(
            downscaled=True, paused=False, offering_id=7, uuid="abc"
        )
        unrestricted = mock.MagicMock(downscaled=False, paused=False)
        with mock.patch.object(
            policy_handlers, "schedule_slurm_policy_evaluation"
        ) as schedule_mock:
            for resource in (unrestricted, restricted):
                domain_events.publish(
                    orders_events.ResourceLimitsApplied(resource=resource, order=None)
                )
        schedule_mock.assert_called_once_with(7, "abc")

    def test_order_event_subscribers_run_on_commit(self):
        # Nothing at startup notices a missing subscription, so this does.
        expected = {
            orders_events.ResourceProvisioned: (
                accounts_handlers.create_offering_user_for_new_resource
            ),
            orders_events.ResourceLimitsApplied: (
                policy_handlers.reevaluate_slurm_policies_when_limits_updated
            ),
            orders_events.OrderInfoSet: site_agent_handlers.publish_order_info,
        }
        for event_type, handler in expected.items():
            with self.subTest(event_type.__name__):
                self.assertIn(
                    (handler, domain_events.Tier.ON_COMMIT),
                    [
                        (s.handler, s.tier)
                        for s in domain_events.subscriptions(event_type)
                    ],
                )

    def test_required_signal_listeners_connected(self):
        self.assertEqual(
            marketplace_checks.marketplace_signal_listeners_connected(None), []
        )
        self.assertEqual(invoices_checks.invoices_signal_listeners_connected(None), [])

        def unrelated_listener(**kwargs):
            pass

        unrelated_listener.__module__ = "waldur_mastermind.support.handlers"
        signal = marketplace_signals.resource_grace_period_changed
        dispatch_uid = (
            "waldur_mastermind.marketplace_site_agent."
            "push_resource_when_grace_period_changes"
        )
        signal.connect(
            unrelated_listener,
            sender=resources_models.Resource,
            weak=False,
            dispatch_uid="test_unrelated_listener",
        )
        signal.disconnect(
            sender=resources_models.Resource,
            dispatch_uid=dispatch_uid,
        )
        try:
            # Another app's listener is connected, yet the site agent's is missing.
            self.assertTrue(signal.has_listeners(resources_models.Resource))
            errors = marketplace_checks.marketplace_signal_listeners_connected(None)
        finally:
            signal.disconnect(
                sender=resources_models.Resource,
                dispatch_uid="test_unrelated_listener",
            )
            signal.connect(
                site_agent_module_handlers.push_resource_when_grace_period_changes,
                sender=resources_models.Resource,
                dispatch_uid=dispatch_uid,
            )
        self.assertEqual([error.id for error in errors], ["waldur.marketplace.E002"])
        self.assertIn("resource_grace_period_changed", errors[0].msg)

    def test_proposal_provider_and_customer_extensions(self):
        self.assertIsNotNone(marketplace_hooks.proposal.get())
        self.assertTrue(
            any(
                isinstance(
                    backend, proposal_filters.CustomerCallManagingOrganisationFilter
                )
                for backend in structure_filters.ExternalCustomerFilterBackend._filters
            )
        )
        serializer_receivers = core_signals.pre_serializer_fields._live_receivers(
            structure_serializers.CustomerSerializer
        )[0]
        self.assertIn(
            proposal_serializers.add_call_managing_organization_uuid,
            serializer_receivers,
        )

        sentinel_qs = mock.MagicMock()
        with (
            mock.patch.object(
                proposal_managers,
                "annotate_offerings_open_for_proposals",
                return_value=sentinel_qs,
            ) as annotate_mock,
            mock.patch.object(
                proposal_models.RequestedOffering.objects,
                "offering_ids_in_active_calls",
                return_value=[1, 2],
            ) as active_ids_mock,
            mock.patch.object(
                proposal_models.RequestedOffering.objects,
                "offering_ids_open_for_proposals",
                return_value=[3],
            ) as open_ids_mock,
        ):
            self.assertIs(
                marketplace_hooks.annotate_offerings_open_for_proposals(sentinel_qs),
                sentinel_qs,
            )
            annotate_mock.assert_called_once_with(sentinel_qs)
            self.assertEqual(marketplace_hooks.offering_ids_in_active_calls(), [1, 2])
            active_ids_mock.assert_called_once_with()
            self.assertEqual(marketplace_hooks.offering_ids_open_for_proposals(), [3])
            open_ids_mock.assert_called_once_with()

        with marketplace_hooks.proposal.override(None):
            self.assertIs(
                marketplace_hooks.annotate_offerings_open_for_proposals(sentinel_qs),
                sentinel_qs,
            )
            self.assertFalse(marketplace_hooks.is_offering_open_for_proposals(object()))
            self.assertEqual(marketplace_hooks.offering_ids_in_active_calls(), ())
            self.assertEqual(marketplace_hooks.offering_ids_open_for_proposals(), ())
            self.assertIs(
                marketplace_hooks.filter_orders_from_award(sentinel_qs, False),
                sentinel_qs,
            )
            marketplace_hooks.filter_orders_from_award(sentinel_qs, True)
            sentinel_qs.none.assert_called_once_with()

    def test_invoices_provider_signals_commands_and_serializer_extensions(self):
        self.assertIs(
            marketplace_hooks.invoices_billing.get(),
            invoices_marketplace_hooks.INVOICES_BILLING,
        )
        self.assertIs(
            marketplace_hooks.invoices_reporting.get(),
            invoices_marketplace_hooks.INVOICES_REPORTING,
        )

        # Invoices bills from the resource lifecycle events, in their transaction:
        # nothing at startup notices a missing or on-commit subscription.
        self.assertIn(
            (
                invoices_handlers.bill_resource_lifecycle_event,
                domain_events.Tier.IN_TRANSACTION,
            ),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(
                    resource_events.ResourceLifecycleEvent
                )
            ],
        )
        usage_receivers = signals.post_save._live_receivers(
            marketplace_models.ComponentUsage
        )[0]
        self.assertIn(
            invoices_billing_usage.schedule_component_usage_billing, usage_receivers
        )

        # payment_profiles is injected on MarketplaceProviderCustomerSerializer via pre_serializer_fields.
        serializer_receivers = core_signals.pre_serializer_fields._live_receivers(
            resources_provider_consumer_serializers.MarketplaceProviderCustomerSerializer
        )[0]
        self.assertIn(invoices_serializers.add_payment_profile, serializer_receivers)
        serializer = resources_provider_consumer_serializers.MarketplaceProviderCustomerSerializer()
        self.assertIn("payment_profiles", serializer.fields)

        # Billing commands moved to invoices remain registered globally.
        commands = get_commands()
        self.assertEqual(commands.get("estimate_change"), "waldur_mastermind.invoices")
        self.assertEqual(
            commands.get("rebill_historical_usage"), "waldur_mastermind.invoices"
        )

        # Provider invoice items URL resolves cleanly.
        self.assertEqual(
            reverse("provider-invoice-items-list"), "/api/provider-invoice-items/"
        )

        # Late binding preserves mock.patch on MarketplaceBillingService.handle_renewal.
        sentinel_resource = object()
        sentinel_order = object()
        with mock.patch.object(
            invoices_billing.MarketplaceBillingService, "handle_renewal"
        ) as renewal_mock:
            marketplace_hooks.handle_resource_renewal(sentinel_resource, sentinel_order)
            renewal_mock.assert_called_once_with(sentinel_resource, sentinel_order)

    def test_invoices_provider_fallbacks_when_unregistered(self):
        sentinel_qs = mock.Mock()
        with (
            marketplace_hooks.invoices_billing.override(None),
            marketplace_hooks.invoices_reporting.override(None),
        ):
            marketplace_hooks.handle_resource_renewal(object(), object())
            marketplace_hooks.move_resource_invoice_items(object(), object(), object())
            self.assertIsNone(
                marketplace_hooks.get_invoice_item_for_component_usage(object())
            )
            self.assertFalse(
                marketplace_hooks.has_recent_invoice_items(object(), object())
            )
            self.assertFalse(
                marketplace_hooks.has_mutable_invoice_for_period(object(), 2026, 1)
            )
            self.assertEqual(
                marketplace_hooks.get_historical_allocated_for_component(
                    object(), 2026, 1
                ),
                Decimal(0),
            )
            self.assertEqual(
                marketplace_hooks.get_billed_resource_ids_for_months([(2026, 1)]),
                set(),
            )
            self.assertEqual(
                marketplace_hooks.get_service_provider_revenue(object(), object()),
                [],
            )
            self.assertIs(
                marketplace_hooks.annotate_offerings_with_invoice_costs(
                    sentinel_qs, True, True
                ),
                sentinel_qs,
            )
            self.assertIsNone(
                marketplace_hooks.get_offering_invoice_items(
                    object(), [], object(), object()
                )
            )
            self.assertIs(
                marketplace_hooks.exclude_credit_compensation(sentinel_qs),
                sentinel_qs,
            )
            self.assertEqual(
                marketplace_hooks.get_total_cost_of_active_resources_per_offering(
                    object(), object()
                ),
                [],
            )
            self.assertEqual(
                marketplace_hooks.get_provider_top_customers_by_revenue(
                    object(), object(), 10
                ),
                [],
            )
            self.assertEqual(
                marketplace_hooks.get_offering_revenue_since(object(), object()),
                0,
            )
            self.assertIsNone(marketplace_hooks.get_oldest_invoice_item_year_month())
            self.assertIsNone(
                marketplace_hooks.list_terminated_resource_invoice_items([], 2026, 1)
            )
            self.assertEqual(
                marketplace_hooks.delete_invoice_items_and_update_cache(sentinel_qs),
                (0, 0),
            )

    def test_moved_billing_celery_task_names_registered(self):
        self.assertIn(
            "waldur_mastermind.marketplace.process_component_usage_billing",
            celery_app.tasks,
        )
        self.assertIn(
            "waldur_mastermind.marketplace.refresh_volume_discounts",
            celery_app.tasks,
        )

    def test_marketplace_serializer_invoice_checks_delegate_to_hooks(self):
        fake_customer = SimpleNamespace(id=1)
        fake_resource = SimpleNamespace(project=SimpleNamespace(customer=fake_customer))

        with mock.patch.object(
            marketplace_hooks, "has_mutable_invoice_for_period", return_value=True
        ) as mutable_mock:
            self.assertTrue(
                usage_serializers.has_mutable_invoice_for_period(
                    fake_resource, date(2026, 3, 15)
                )
            )
            mutable_mock.assert_called_once_with(fake_customer, 2026, 3)

        serializer = resources_serializers.ResourceEndDateByProviderSerializer(
            instance=fake_resource
        )
        future_date = (timezone.now() + timedelta(days=14)).date()
        with mock.patch.object(
            marketplace_hooks, "has_recent_invoice_items", return_value=True
        ) as recent_mock:
            with self.assertRaises(rf_exceptions.ValidationError):
                serializer.validate_end_date(future_date)
            recent_mock.assert_called_once()
            self.assertIs(recent_mock.call_args.args[0], fake_resource)

    def test_move_resource_invoice_items_skips_empty_refresh_and_rejects_immutable_target(
        self,
    ):
        # Empty queryset: refresh_open_invoices is not invoked.
        with (
            mock.patch.object(
                invoices_marketplace_hooks.models.InvoiceItem.objects,
                "filter",
                return_value=[],
            ),
            mock.patch.object(
                invoices_marketplace_hooks.billing_discount, "refresh_open_invoices"
            ) as refresh_mock,
        ):
            invoices_marketplace_hooks._move_resource_invoice_items(
                object(), object(), SimpleNamespace(customer=object())
            )
            refresh_mock.assert_not_called()

        # Immutable target invoice: raises MoveResourceException.
        fake_item = SimpleNamespace(
            invoice=SimpleNamespace(year=2026, month=1, pk=10),
        )
        immutable_invoice = SimpleNamespace(
            state=invoices_marketplace_hooks.models.Invoice.States.CREATED
        )
        with (
            mock.patch.object(
                invoices_marketplace_hooks.models.InvoiceItem.objects,
                "filter",
                return_value=[fake_item],
            ),
            mock.patch.object(
                invoices_billing.MarketplaceBillingService,
                "get_or_create_invoice",
                return_value=(immutable_invoice, False),
            ),
        ):
            with self.assertRaises(resources_utils.MoveResourceException):
                invoices_marketplace_hooks._move_resource_invoice_items(
                    object(), object(), SimpleNamespace(customer=object())
                )
