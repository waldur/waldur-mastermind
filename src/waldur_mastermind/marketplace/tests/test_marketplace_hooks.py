import dataclasses
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest import mock

from celery import current_app as celery_app
from django.apps import apps
from django.contrib import admin as django_admin
from django.core.management import get_commands
from django.db.models import signals
from django.test import SimpleTestCase
from django.urls import resolve, reverse
from django.utils import timezone
from rest_framework import exceptions as rf_exceptions
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.core import events as domain_events
from waldur_core.core import mixins as core_mixins
from waldur_core.core import signals as core_signals
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import serializers as structure_serializers
from waldur_core.users import utils as users_utils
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
from waldur_mastermind.marketplace.accounts import handlers as accounts_handlers
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog.options import k8s_sites
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.posix import handlers as posix_handlers
from waldur_mastermind.marketplace.resources import events as resource_events
from waldur_mastermind.marketplace.resources import handlers as resources_handlers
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
from waldur_mastermind.marketplace.usage import utils as usage_utils
from waldur_mastermind.marketplace_openstack import admin as marketplace_openstack_admin
from waldur_mastermind.marketplace_openstack import (
    executors as marketplace_openstack_executors,
)
from waldur_mastermind.marketplace_openstack import (
    k8s_site_infrastructure as marketplace_openstack_k8s,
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
from waldur_mastermind.policy import models as policy_models
from waldur_mastermind.policy import rebill_helpers as policy_rebill_helpers
from waldur_mastermind.promotions import handlers as promotions_handlers
from waldur_mastermind.promotions import models as promotions_models
from waldur_mastermind.proposal import filters as proposal_filters
from waldur_mastermind.proposal import managers as proposal_managers
from waldur_mastermind.proposal import models as proposal_models
from waldur_mastermind.proposal import serializers as proposal_serializers
from waldur_mastermind.support import handlers as support_handlers
from waldur_openstack import instance_reports as openstack_instance_reports
from waldur_pid import admin as pid_admin
from waldur_pid import mixins as pid_mixins
from waldur_pid import tasks as pid_tasks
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
        for slot in (*marketplace_checks.SLOTS, *invoices_hooks.SLOTS):
            self.assertTrue(apps.is_installed(slot.providing_app), slot)
        self.assertLessEqual(
            set(marketplace_hooks.SLOTS), set(marketplace_checks.SLOTS)
        )
        self.assertIn(k8s_sites.site_infrastructure, marketplace_checks.SLOTS)

        self.assertEqual(marketplace_checks.missing_providers(), [])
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

        # A port a domain declares is checked with the kernel's hooks.
        with k8s_sites.site_infrastructure.override(None):
            errors = marketplace_checks.marketplace_hooks_registered(None)
        self.assertEqual(
            [(e.id, e.msg) for e in errors],
            [
                (
                    "waldur.marketplace.E001",
                    "Marketplace hook 'k8s_site_infrastructure' is not registered "
                    "although waldur_mastermind.marketplace_openstack is installed.",
                )
            ],
        )

        with invoices_hooks.policy.override(None):
            errors = invoices_checks.invoices_hooks_registered(None)
        self.assertEqual([e.id for e in errors], ["waldur.invoices.E001"])

    def test_check_allows_missing_provider_when_app_not_installed(self):
        with (
            marketplace_hooks.policy.override(None),
            mock.patch.object(
                apps,
                "is_installed",
                side_effect=lambda app: app != "waldur_mastermind.policy",
            ),
        ):
            self.assertEqual(marketplace_checks.missing_providers(), [])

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

    def test_freeipa_username_comes_from_the_external_profile_and_signal_connected(
        self,
    ):
        user = object()
        provider = users_utils.external_profile_provider.get()
        self.assertIs(provider.get_username, freeipa_handlers.resolve_freeipa_username)
        with users_utils.external_profile_provider.override(
            dataclasses.replace(provider, get_username=lambda _user: "ipa-user")
        ):
            self.assertEqual(
                accounts_utils.create_username_from_freeipa_profile(user),
                "ipa-user",
            )

        with users_utils.external_profile_provider.override(None):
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

    def test_pid_mixin_url_and_offering_admin_actions(self):
        self.assertIs(pid_mixins.DataciteMixin, core_mixins.DataciteMixin)
        self.assertTrue(
            issubclass(marketplace_models.Offering, core_mixins.DataciteMixin)
        )
        self.assertEqual(
            reverse("marketplace-offering-referral-list"),
            "/api/marketplace-offering-referrals/",
        )

        # Marketplace declares only its own action; waldur_pid adds its own to
        # the registered admin.
        self.assertEqual(marketplace_admin.OfferingAdmin.actions, ["activate"])
        offering_admin = django_admin.site.get_model_admin(marketplace_models.Offering)
        self.assertEqual(
            offering_admin.actions, ["activate", *pid_admin.OFFERING_ACTIONS]
        )
        request = mock.MagicMock()
        # Site-wide actions (delete_selected) are offered too.
        self.assertLessEqual(
            {
                "activate",
                "datacite_registration",
                "datacite_update",
                "link_doi_with_collection",
                "offering_referrals_pull",
            },
            {name for name, _description in offering_admin.get_action_choices(request)},
        )

        offering = SimpleNamespace(pk=1)
        queryset = mock.MagicMock()
        queryset.filter.return_value.all.return_value = [offering]
        queryset.filter.return_value.count.return_value = 1
        queryset.exclude.return_value.all.return_value = [offering]
        queryset.exclude.return_value.count.return_value = 1
        with (
            mock.patch.object(pid_utils, "create_doi") as create_mock,
            mock.patch.object(pid_utils, "update_doi") as update_mock,
            mock.patch.object(pid_tasks, "link_doi_with_collection") as link_mock,
            mock.patch.object(pid_tasks, "update_referrable") as referrable_mock,
            mock.patch.object(
                pid_admin.core_utils, "serialize_instance", return_value="offering:1"
            ),
            mock.patch.object(offering_admin, "message_user"),
        ):
            pid_admin.datacite_registration(offering_admin, request, queryset)
            pid_admin.datacite_update(offering_admin, request, queryset)
            pid_admin.link_doi_with_collection(offering_admin, request, queryset)
            pid_admin.offering_referrals_pull(offering_admin, request, queryset)
        queryset.filter.assert_called_once_with(datacite_doi="")
        create_mock.assert_called_once_with(offering)
        update_mock.assert_called_once_with(offering)
        link_mock.delay.assert_called_once_with("offering:1")
        referrable_mock.delay.assert_called_once_with("offering:1")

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
        # The plugin's built-in components stored in MB.
        self.assertEqual(
            usage_utils._mb_component_types(
                marketplace_enums.OPENSTACK_TENANT_OFFERING
            ),
            frozenset(
                {
                    marketplace_enums.OPENSTACK_RAM_TYPE,
                    marketplace_enums.OPENSTACK_STORAGE_TYPE,
                }
            ),
        )
        self.assertEqual(
            usage_utils._mb_component_types("Unknown.Offering"), frozenset()
        )

        # The Kubernetes site checks ask OpenStack through a catalog port.
        self.assertIsInstance(
            k8s_sites.site_infrastructure.get(),
            marketplace_openstack_k8s.OpenStackSiteInfrastructure,
        )
        self.assertEqual(k8s_sites.site_infrastructure.get().networks(object()), [])
        self.assertEqual(k8s_sites._vpc_networks(None), [])
        with k8s_sites.site_infrastructure.override(None):
            self.assertEqual(k8s_sites._site_flavor_list(object()), [])
            self.assertEqual(k8s_sites._vpc_networks(object()), [])

        # Marketplace declares only its own resource actions; the OpenStack
        # ones are added to the registered admin by marketplace_openstack.
        self.assertEqual(
            marketplace_admin.ResourceAdmin.actions,
            ["terminate_resources", "hard_delete_terminated"],
        )
        self.assertEqual(marketplace_admin.ResourceAdmin.extra_actions, [])
        resource_admin = django_admin.site.get_model_admin(marketplace_models.Resource)
        self.assertEqual(
            resource_admin.actions,
            [
                "terminate_resources",
                "hard_delete_terminated",
                marketplace_openstack_admin.restore_limits,
            ],
        )
        self.assertIs(
            marketplace_openstack_admin.restore_limits.executor,
            marketplace_openstack_executors.RestoreTenantLimitsExecutor,
        )
        self.assertEqual(
            marketplace_openstack_admin.restore_limits.get_action_name(resource_admin),
            "restore_limits",
        )
        request = mock.MagicMock()
        self.assertIn(
            "restore_limits",
            {name for name, _description in resource_admin.get_action_choices(request)},
        )

        self.assertEqual(
            resource_admin.get_extra_actions(),
            [
                marketplace_openstack_admin.create_resources_for_lost_instances_and_volumes
            ],
        )
        with (
            mock.patch.object(
                marketplace_openstack_admin.tasks,
                "create_resources_for_lost_instances_and_volumes",
            ) as task_mock,
            mock.patch.object(marketplace_openstack_admin.messages, "info"),
        ):
            response = marketplace_openstack_admin.create_resources_for_lost_instances_and_volumes(
                request
            )
        task_mock.delay.assert_called_once_with()
        self.assertEqual(response.status_code, 302)

        # The reports are served by waldur_openstack on the stats prefix.
        self.assertFalse(hasattr(stats_views.StatsViewSet, "openstack_instances"))
        for path in (
            "/api/marketplace-stats/openstack_instances/",
            "/api/marketplace-stats/openstack_instances_aggregate/",
        ):
            self.assertIs(
                resolve(path).func.cls,
                openstack_instance_reports.OpenStackInstanceReportViewSet,
            )

    def test_site_agent_configuration_and_provider(self):
        self.assertTrue(agent_configuration.CATALOGUE_PATH.exists())

        sentinel_resource = object()
        with mock.patch.object(
            site_agent_utils, "push_resource_update_message"
        ) as push_mock:
            domain_events.publish(
                resource_events.ResourceGracePeriodChanged(
                    resource=sentinel_resource,
                    event_type="marketplace_resource_grace_period_started",
                )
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

        provider = marketplace_hooks.policy.get()
        offering = object()
        with mock.patch.object(policy_models, "SlurmPeriodicUsagePolicy") as model:
            model.objects.filter.return_value.exists.return_value = True
            self.assertTrue(marketplace_hooks.policy_sets_backend_limits(offering))
        model.objects.filter.assert_called_once_with(scope=offering)
        self.assertIsNotNone(provider)
        with marketplace_hooks.policy.override(None):
            self.assertFalse(marketplace_hooks.policy_sets_backend_limits(object()))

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

    def test_event_subscribers_run_on_commit(self):
        # Nothing at startup notices a missing subscription, so this does.
        expected = {
            catalog_events.OfferingMoved: (
                posix_handlers.ensure_groups_on_offering_moved
            ),
            resource_events.ResourceMoved: (
                posix_handlers.ensure_group_on_resource_moved
            ),
            resource_events.ResourceGracePeriodChanged: (
                site_agent_module_handlers.push_resource_when_grace_period_changes
            ),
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

    def test_resources_take_missing_option_values_in_the_transaction(self):
        # The options and the values they imply on resources are written
        # together: an on-commit subscription would let them part.
        self.assertIn(
            (
                resources_handlers.fill_missing_resource_options,
                domain_events.Tier.IN_TRANSACTION,
            ),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(
                    catalog_events.OfferingResourceOptionsChanged
                )
            ],
        )

    def test_required_signal_listeners_connected(self):
        self.assertEqual(invoices_checks.invoices_signal_listeners_connected(None), [])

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
