"""The counters of the marketplace architecture metrics, on small sources and on the real docs."""

import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import marketplace_metrics as metrics  # noqa: E402

MP = metrics.MP


def source(module: str, text: str, *, package: bool = False) -> metrics.SourceFile:
    path = metrics.SRC / Path(*module.split("."))
    path = path / "__init__.py" if package else path.with_suffix(".py")
    return metrics.SourceFile.from_text(module, textwrap.dedent(text), path=path)


# --- package boundary --------------------------------------------------------


def test_marketplace_openstack_is_not_inside_the_marketplace():
    assert metrics.in_package(f"{MP}.resources.models", MP)
    assert metrics.in_package(MP, MP)
    assert not metrics.in_package("waldur_mastermind.marketplace_openstack", MP)
    assert not metrics.in_package("waldur_mastermind.marketplace_openstack.utils", MP)


def test_imports_of_marketplace_openstack_are_not_marketplace_imports():
    importer = source(
        "waldur_mastermind.policy.handlers",
        """
        from waldur_mastermind.marketplace_openstack import utils as openstack_utils
        from waldur_mastermind.marketplace.resources import utils, models
        from waldur_mastermind.marketplace.enums import OrderStates
        """,
    )
    found = metrics.external_imports([importer])
    assert [s.text for s in found["bypass"]] == [f"{MP}.resources.utils"]
    assert [s.text for s in found["read_model"]] == [f"{MP}.resources.models"]
    assert [s.text for s in found["public"]] == [f"{MP}.enums.OrderStates"]


def test_marketplace_openstack_files_are_outside_the_marketplace_and_count_as_external():
    importer = source(
        "waldur_mastermind.marketplace_openstack.views",
        """
        from django.db import transaction
        from waldur_mastermind.marketplace.orders import callbacks

        @transaction.atomic
        def view():
            pass
        """,
    )
    assert metrics.external_imports([importer])["bypass"]
    assert metrics.http_transactions([importer], set()) == {
        "views": [],
        "serializers": [],
    }


def test_kernel_modules_are_public_only_at_the_top_level():
    importer = source(
        "waldur_mastermind.infosystem.bindings",
        """
        from waldur_mastermind.marketplace import billing_mode, dependents
        from waldur_mastermind.marketplace.dependents import dependents_of
        from waldur_mastermind.marketplace.resources import offering_dependents
        from waldur_mastermind.marketplace.resources.dependents import x
        """,
    )
    found = metrics.external_imports([importer])
    assert [s.text for s in found["public"]] == [
        f"{MP}.billing_mode",
        f"{MP}.dependents",
        f"{MP}.dependents.dependents_of",
    ]
    assert [s.text for s in found["bypass"]] == [
        f"{MP}.resources.offering_dependents",
        f"{MP}.resources.dependents.x",
    ]


def test_tach_ignored_imports_are_skipped():
    importer = source(
        "waldur_mastermind.invoices.billing",
        """
        # tach-ignore(waldur/waldur-mastermind#1495: migrate to services)
        from waldur_mastermind.marketplace.resources import utils
        """,
    )
    assert metrics.external_imports([importer])["bypass"] == []


# --- M1 ----------------------------------------------------------------------


def test_order_constructions_resolve_the_marketplace_order():
    caller = source(
        "waldur_mastermind.policy.policy_actions",
        """
        from waldur_mastermind.marketplace.orders import models as orders_models
        from waldur_mastermind.marketplace.orders.models import Order

        def act():
            orders_models.Order(project=None)
            Order.objects.create(project=None)
            Order.objects.filter(state=1)
        """,
    )
    own_order = source(
        "waldur_mastermind.waldur_arrow.models",
        """
        class Order:
            pass

        def build():
            return Order()
        """,
    )
    service = source(
        f"{MP}.orders.services.placement",
        """
        from waldur_mastermind.marketplace.orders.models import Order

        def place_order():
            return Order()
        """,
    )
    sites = metrics.order_constructions([caller, own_order, service])
    assert [s.text for s in sites] == ["Order(...)", "Order.objects.create(...)"]


def test_relative_imports_resolve_inside_the_package():
    serializer = source(
        f"{MP}.orders.serializers",
        """
        from . import models

        def build():
            return models.Order()
        """,
    )
    assert len(metrics.order_constructions([serializer])) == 1


# --- M2 ----------------------------------------------------------------------


def test_transactions_in_serializers_count():
    serializers = source(
        f"{MP}.orders.serializers",
        """
        from django.db import transaction
        from django.db.transaction import atomic

        class OrderSerializer:
            @transaction.atomic
            def create(self, data):
                with transaction.atomic():
                    pass

            @atomic
            def update(self, instance, data):
                pass
        """,
    )
    item_serializers = source(
        f"{MP}.resources.item_serializers",
        """
        from django.db import transaction

        def save():
            with transaction.atomic():
                pass
        """,
    )
    views = source(
        f"{MP}.resources.views",
        """
        from django.db import transaction

        @transaction.atomic
        def terminate():
            pass
        """,
    )
    utils = source(
        f"{MP}.resources.utils",
        """
        from django.db import transaction

        @transaction.atomic
        def helper():
            pass
        """,
    )
    found = metrics.http_transactions(
        [serializers, item_serializers, views, utils], set()
    )
    assert len(found["serializers"]) == 4
    assert len(found["views"]) == 1


def test_composed_viewset_modules_count_as_views():
    shell = source(
        f"{MP}.provider_offerings",
        """
        from django.db import transaction

        @transaction.atomic
        def action():
            pass
        """,
    )
    found = metrics.http_transactions([shell], {f"{MP}.provider_offerings"})
    assert len(found["views"]) == 1


def test_model_writes_in_views_and_serializers():
    views = source(
        f"{MP}.catalog.views",
        """
        from waldur_core.permissions import models as permission_models
        from waldur_mastermind.marketplace.catalog import models as catalog_models

        class OfferingViewSet:
            def add_endpoint(self, offering, serializer, storage, data):
                catalog_models.OfferingAccessEndpoint.objects.create(offering=offering)
                offering.endpoints.filter(uuid=1).delete()
                offering.save(update_fields=["name"])
                permission_models.RoleAvailability.objects.get_or_create(role=1)
                serializer.save()
                offering_serializer.save()
                self.save()
                super().save()
                storage.save("name", data)
                data.update({"a": 1})
        """,
    )
    serializers = source(
        f"{MP}.catalog.serializers",
        """
        class OfferingUpdateSerializer:
            def update(self, instance, validated_data):
                instance.save()
                return instance
        """,
    )
    utils = source(
        f"{MP}.catalog.utils",
        """
        def write(offering):
            offering.save()
        """,
    )
    found = metrics.http_model_writes([views, serializers, utils], set())
    assert [s.text for s in found["views"]] == [
        "OfferingAccessEndpoint.objects…create",
        "queryset….delete()",
        "offering.save()",
    ]
    assert [s.text for s in found["serializers"]] == ["instance.save()"]


# --- M3 ----------------------------------------------------------------------


def test_handlers_moved_between_models_fail_the_ratchet():
    def handlers(**counts):
        m = metrics.Metric("M3", "", "")
        metrics.record_signal_handlers(
            m,
            metrics.SignalRegistrations(
                {
                    model: [metrics.Site("apps.py", model)] * counts.get(model, 0)
                    for model in metrics.MODEL_CLASSES
                },
                [],
            ),
        )
        return metrics.to_json([m])

    comparison = metrics.compare(
        handlers(Resource=2, Offering=1), handlers(Resource=1, Offering=2)
    )
    assert comparison.worse == ["M3.signal_handlers_offering: 1 -> 2"]
    assert comparison.better == ["M3.signal_handlers_resource: 2 -> 1"]


def test_loop_signal_registrations_are_expanded():
    apps = source(
        f"{MP}.apps",
        """
        from django.db.models import signals
        from waldur_mastermind.marketplace import models

        def ready():
            for model in (models.Resource, models.Offering, models.Plan):
                signals.post_save.connect(handler, sender=model)

            for signal in (signals.post_save, signals.post_delete):
                signal.connect(handler, sender=models.Order)

            senders = [models.Resource]
            for model in senders:
                signals.pre_delete.connect(handler, sender=model)

            for index, model in enumerate(get_models()):
                signals.post_save.connect(handler, sender=model)

            signals.post_save.connect(handler, sender=models.Plan)
        """,
    )
    found = metrics.model_signal_registrations([apps])
    assert len(found.by_model["Resource"]) == 2
    assert len(found.by_model["Offering"]) == 1
    assert len(found.by_model["Order"]) == 2
    assert len(found.unresolved) == 1


def test_receiver_decorators_count_like_connect():
    handlers = source(
        "waldur_mastermind.invoices.handlers",
        """
        from django.db.models.signals import post_save
        from django.dispatch import receiver
        from waldur_mastermind.marketplace.resources.models import Resource

        @receiver(post_save, sender=Resource)
        def on_save(sender, instance, **kwargs):
            pass
        """,
    )
    assert len(metrics.model_signal_registrations([handlers]).by_model["Resource"]) == 1


def test_custom_signals_are_not_model_signals():
    apps = source(
        f"{MP}.apps",
        """
        from waldur_mastermind.marketplace import models, signals

        signals.offering_moved.connect(handler, sender=models.Offering)
        """,
    )
    assert metrics.model_signal_registrations([apps]).by_model["Offering"] == []


def test_tracker_calls_count_in_the_marketplace_only():
    inside = source(
        f"{MP}.resources.handlers",
        """
        def handler(instance):
            if instance.tracker.has_changed("state"):
                return instance.tracker.previous("state")
        """,
    )
    outside = source(
        "waldur_mastermind.invoices.handlers",
        """
        def handler(instance):
            return instance.tracker.has_changed("state")
        """,
    )
    assert len(metrics.tracker_calls([inside, outside])) == 2


# --- M4 ----------------------------------------------------------------------


def test_hook_slots_typed_and_untyped():
    hooks = source(
        f"{MP}.hooks",
        """
        from collections.abc import Callable
        from dataclasses import dataclass
        from typing import Any

        from waldur_core.core.slots import Slot

        @dataclass(frozen=True)
        class UntypedProvider:
            call: Callable[[Any], None]

        @dataclass(frozen=True)
        class TypedProvider:
            call: Callable[[int], str]

        _resolver: Callable[..., str] | None = None
        typed_slot = Slot[TypedProvider]("typed", providing_app="x")
        untyped_slot = Slot[Callable[[Any], int]]("untyped", providing_app="x")
        """,
    )
    assert metrics.hook_slots(hooks) == {
        "UntypedProvider": True,
        "TypedProvider": False,
        "_resolver": True,
        "typed_slot": False,
        "untyped_slot": True,
    }


# --- M6 ----------------------------------------------------------------------


def test_instance_writes_skip_variables_named_after_other_models():
    proposal_models = source(
        "waldur_mastermind.proposal.models",
        """
        class RequestedOffering:
            pass

        class RequestedOfferingStates:
            pass
        """,
    )
    views = source(
        "waldur_mastermind.proposal.views",
        """
        from waldur_mastermind.marketplace.catalog import models as catalog_models

        def approve(requested_offering, offering, resource):
            requested_offering.save()
            offering.save()
            resource.delete()
        """,
    )

    assert metrics.other_model_names([proposal_models, views]) == {"requested_offering"}
    found = metrics.external_mutations([proposal_models, views])
    assert [s.text for s in found["instance"]] == [
        "offering.save()",
        "resource.delete()",
    ]


# --- M7 ----------------------------------------------------------------------

CONTEXT_TABLE = """
| # | Context | Packages | Owns |
|---|---------|----------|------|
| 1 | Catalog | `catalog` | offerings |
| 3 | Provisioning | `orders`, `resources` | orders and resources |
| 4 | Provider accounts | `accounts`, `posix`, `resource_projects` | accounts |
| 5 | Metering | `usage` | usage |
"""


def test_intra_context_cycles_do_not_count():
    context_map = metrics.ContextMap.from_doc(CONTEXT_TABLE)
    tach = {
        f"{MP}.catalog": [],
        f"{MP}.orders": [f"{MP}.resources", f"{MP}.catalog"],
        f"{MP}.resources": [f"{MP}.orders", f"{MP}.catalog", f"{MP}.enums"],
        f"{MP}.accounts": [f"{MP}.posix", f"{MP}.orders"],
        f"{MP}.posix": [f"{MP}.accounts", f"{MP}.resource_projects"],
        f"{MP}.resource_projects": [f"{MP}.posix"],
        f"{MP}.usage": [f"{MP}.resources"],
        f"{MP}.enums": [],
    }
    assert metrics.cross_context_cycles(tach, context_map) == []

    tach[f"{MP}.resources"].append(f"{MP}.usage")
    assert metrics.cross_context_cycles(tach, context_map) == [
        f"{MP}.orders",
        f"{MP}.resources",
        f"{MP}.usage",
    ]


def test_back_edges_run_against_the_context_order():
    context_map = metrics.ContextMap.from_doc(CONTEXT_TABLE)
    module_paths = [
        f"{MP}.{name}" for name in ("catalog", "orders", "resources", "usage")
    ]
    resources = source(
        f"{MP}.resources.views",
        """
        from waldur_mastermind.marketplace.usage import spending_limits
        from waldur_mastermind.marketplace.orders import models
        from waldur_mastermind.marketplace.catalog import models as catalog_models
        """,
    )
    sites = metrics.back_edge_imports([resources], module_paths, context_map)
    assert [s.text for s in sites] == [
        f"Provisioning -> Metering: {MP}.usage.spending_limits"
    ]


def test_the_real_context_table_parses():
    context_map = metrics.ContextMap.from_doc(metrics.MODULARIZATION_DOC.read_text())
    assert context_map.contexts["orders"][1] == "Provisioning"
    assert context_map.contexts["resources"] == context_map.contexts["orders"]
    assert context_map.leads["Catalog"] == "catalog"
    assert context_map.context_of(f"{MP}.pricing") is None
    assert context_map.context_of(f"{MP}.enums") is None
    assert context_map.context_of(MP) is None


# --- M10 ---------------------------------------------------------------------


def test_complexity_counts_like_ruff():
    module = source(
        f"{MP}.resources.utils",
        """
        def f(a, b):
            if a and b:          # +1 (the boolean operator adds nothing)
                pass
            elif b:              # +1
                pass
            else:
                pass
            for x in a:          # +1
                pass
            try:
                pass
            except ValueError:   # +1
                pass
            except KeyError:     # +1
                pass
            else:                # +1
                pass
            with open(a):
                while b:         # +1
                    pass
            return [x for x in a if x]
        """,
    )
    function = module.tree.body[0]
    assert 1 + metrics._complexity(function.body) == 8
    assert metrics.complexity_hotspots([module], limit=8)
    assert not metrics.complexity_hotspots([module], limit=9)


def test_the_watched_complexity_is_below_the_limit():
    branches = "\n".join(f"    if a == {i}:\n        pass" for i in range(15))
    module = source(f"{MP}.resources.utils", f"def f(a):\n{branches}\n")
    assert metrics.COMPLEXITY_WATCH < metrics.COMPLEXITY_LIMIT
    assert metrics.complexity_hotspots([module], limit=metrics.COMPLEXITY_WATCH)
    assert not metrics.complexity_hotspots([module])


# --- M11 ---------------------------------------------------------------------


def test_type_checked_files_count_only_marketplace_paths():
    ci = textwrap.dedent(
        """
        Run type checkings:
          script:
            - |
              uv run ty check \\
                src/waldur_mastermind/marketplace/plugins.py \\
                src/waldur_mastermind/marketplace_openstack/apps.py \\
                --outputjson
            - uv run pytest src/waldur_mastermind/marketplace/apps.py
        Other:
          script:
            - !reference [.anchors, script]
        """
    )
    assert metrics.type_checked_files(ci) == [
        "src/waldur_mastermind/marketplace/plugins.py"
    ]


# --- the ratchet ---------------------------------------------------------------


def _snapshot(**values):
    return {
        "metrics": {
            "M1": {
                "ratchet": {
                    key: {"value": value, "better": better}
                    for key, (value, better) in values.items()
                }
            }
        }
    }


def test_compare_flags_worse_and_unrecorded_better():
    baseline = _snapshot(a=(5, "lower"), b=(2, "higher"), c=(1, "lower"))

    same = metrics.compare(
        baseline, _snapshot(a=(5, "lower"), b=(2, "higher"), c=(1, "lower"))
    )
    assert same.ok

    worse = metrics.compare(
        baseline, _snapshot(a=(6, "lower"), b=(1, "higher"), c=(1, "lower"))
    )
    assert worse.worse == ["M1.a: 5 -> 6", "M1.b: 2 -> 1"]
    assert worse.better == []

    better = metrics.compare(
        baseline,
        _snapshot(a=(4, "lower"), b=(2, "higher"), c=(1, "lower"), d=(0, "lower")),
    )
    assert better.worse == []
    assert better.better == ["M1.a: 5 -> 4", "M1.d: new, 0"]
    assert not better.ok


# --- M13 ---------------------------------------------------------------------


def _cohesion_sources():
    catalog = source(
        f"{MP}.catalog.serializers",
        """
        from rest_framework import serializers
        from waldur_core.core.signals import pre_serializer_fields

        class OfferingSerializer(serializers.Serializer):
            pass

        class ScopeSerializer(serializers.Serializer):
            pass

        class TreeSerializer(serializers.Serializer):
            scope = ScopeSerializer()

        class SharedBaseSerializer(serializers.Serializer):
            pass

        class LeftoverSerializer(serializers.Serializer):
            pass

        class OrphanParentSerializer(serializers.Serializer):
            child = LeftoverSerializer()

        def add_fields(sender, fields, **kwargs):
            pass

        class UsedBySettingsSerializer(serializers.Serializer):
            pass

        class ReexportedSerializer(serializers.Serializer):
            pass

        class UsedByOtherAppSerializer(serializers.Serializer):
            pass

        class UsedByCommandSerializer(serializers.Serializer):
            pass

        class ReportSectionSerializer(serializers.Serializer):
            pass

        class ReportSerializer(serializers.Serializer):
            report = ReportSectionSerializer(many=True)

        class RoutedByServerSerializer(serializers.Serializer):
            pass

        pre_serializer_fields.connect(add_fields, sender=OfferingSerializer)
        """,
    )
    catalog_views = source(
        f"{MP}.catalog.views",
        """
        from . import serializers
        from .serializers import ReexportedSerializer

        class OfferingViewSet:
            serializer_class = serializers.OfferingSerializer

        class BaseServiceProviderViewSet:
            serializer_class = serializers.SharedBaseSerializer

        class RoutedByServerViewSet:
            serializer_class = serializers.RoutedByServerSerializer
        """,
    )
    catalog_urls = source(
        f"{MP}.catalog.urls",
        """
        from . import views

        def register_urls(router):
            router.register("offerings", views.OfferingViewSet)
        """,
    )
    posix_views = source(
        f"{MP}.posix.views",
        """
        from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
        from waldur_mastermind.marketplace.catalog.views import ReexportedSerializer

        class TreeMixin:
            tree_serializer_class = catalog_serializers.TreeSerializer

        class Subclass(catalog_serializers.SharedBaseSerializer):
            other = ReexportedSerializer()
        """,
    )
    orders_views = source(
        f"{MP}.orders.views",
        """
        from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
        from waldur_mastermind.marketplace.catalog.views import ReexportedSerializer

        class OrderViewSet:
            serializer_class = ReexportedSerializer

        class ReportViewSet:
            submit_report_serializer_class = catalog_serializers.ReportSerializer
        """,
    )
    shell = source(
        f"{MP}.service_providers",
        """
        from waldur_mastermind.marketplace.catalog import views

        class ServiceProviderViewSet(views.BaseServiceProviderViewSet):
            pass
        """,
    )
    settings = source(
        "waldur_core.server.base_settings",
        """
        SERIALIZERS = ["waldur_mastermind.marketplace.catalog.serializers.UsedBySettingsSerializer"]
        """,
    )
    other_app = source(
        "waldur_mastermind.booking.serializers",
        """
        from waldur_mastermind.marketplace.catalog import serializers

        class BookingSerializer(serializers.UsedByOtherAppSerializer):
            pass

        def process_report(data):
            return serializers.ReportSerializer(data=data)
        """,
    )
    server_urls = source(
        "waldur_core.server.urls",
        """
        from waldur_mastermind.marketplace.catalog.views import RoutedByServerViewSet

        def register(router):
            router.register("routed", RoutedByServerViewSet)
        """,
    )
    command = source(
        f"{MP}.management.commands.export_offering",
        """
        from waldur_mastermind.marketplace.catalog.serializers import UsedByCommandSerializer

        def export_offering(offering):
            return UsedByCommandSerializer(offering).data
        """,
    )
    return [
        command,
        catalog,
        catalog_views,
        catalog_urls,
        posix_views,
        orders_views,
        shell,
        settings,
        other_app,
        server_urls,
    ]


def test_http_cohesion_finds_dead_and_misplaced_symbols():
    context_map = metrics.ContextMap.from_doc(CONTEXT_TABLE)
    found = metrics.http_cohesion(_cohesion_sources(), context_map)

    # An internal cluster reached by nothing in production is dead whole.
    assert sorted(s.text for s in found.dead if "/catalog/" in s.where) == [
        "LeftoverSerializer",
        "OrphanParentSerializer",
    ]
    # A cluster used only by another context belongs there, even when its
    # members reference each other inside the catalog.
    assert sorted(s.text for s in found.misplaced["Provider accounts"]) == [
        "ScopeSerializer (Catalog -> Provider accounts)",
        "TreeSerializer (Catalog -> Provider accounts)",
    ]
    # A re-export resolves to the defining module, and two contexts make it shared.
    assert [s.text for s in found.misplaced["shared"]] == [
        "ReexportedSerializer (Catalog -> shared)"
    ]
    # Another app using it as well does not keep it in the catalog: the app
    # can import it from where it belongs.
    assert sorted(s.text for s in found.misplaced["Provisioning"]) == [
        "ReportSectionSerializer (Catalog -> Provisioning)",
        "ReportSerializer (Catalog -> Provisioning)",
    ]
    assert set(found.misplaced) == {"Provider accounts", "Provisioning", "shared"}


def test_http_cohesion_keeps_symbols_used_at_home():
    context_map = metrics.ContextMap.from_doc(CONTEXT_TABLE)
    found = metrics.http_cohesion(_cohesion_sources(), context_map)
    flagged = {s.text.split()[0] for s in found.dead} | {
        s.text.split()[0] for sites in found.misplaced.values() for s in sites
    }
    # Routed by urls or by the composition root, connected at module level,
    # composed by the app shell (and subclassed downstream), named in
    # settings, used only by another app or by a management command.
    for name in (
        "OfferingSerializer",
        "add_fields",
        "SharedBaseSerializer",
        "BaseServiceProviderViewSet",
        "UsedBySettingsSerializer",
        "UsedByOtherAppSerializer",
        "UsedByCommandSerializer",
        "OfferingViewSet",
        "RoutedByServerViewSet",
        "RoutedByServerSerializer",
    ):
        assert name not in flagged
