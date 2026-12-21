"""Tests for waldur_core.core.filter_contributions."""

import django_filters
from django.core.exceptions import ImproperlyConfigured
from django.db.models import Case, IntegerField, Value, When
from django.db.models.functions import Length
from django.test import TestCase
from django_filters.rest_framework import DjangoFilterBackend
from django_filters.widgets import BooleanWidget
from drf_spectacular.contrib.django_filters import DjangoFilterExtension
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.core import filter_contributions
from waldur_core.core.filter_contributions import (
    ContributedFilterSet,
    ContributedOrderingFilter,
    FilterContext,
    FilterContribution,
    OrderContribution,
    PrefixOrderContribution,
    with_context,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories


class _BaseCustomerFilter(ContributedFilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")
    o = django_filters.OrderingFilter(fields=(("name", "name"),))

    class Meta:
        model = structure_models.Customer
        fields = []


class _SubCustomerFilter(_BaseCustomerFilter):
    abbreviation = django_filters.CharFilter(lookup_expr="icontains")


class _PlainCustomerFilter(django_filters.FilterSet):
    class Meta:
        model = structure_models.Customer
        fields = ["name"]


class _OrderlessCustomerFilter(ContributedFilterSet):
    name = django_filters.CharFilter(lookup_expr="icontains")

    class Meta:
        model = structure_models.Customer
        fields = []


class FilterContributionRegistrationTest(TestCase):
    def test_non_contributed_filterset_is_refused(self):
        contribution = FilterContribution(
            key="test.a",
            filters={"extra": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        with filter_contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_PlainCustomerFilter, contribution)

    def test_empty_key_or_empty_contribution_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(
                key="",
                filters={"x": django_filters.CharFilter(method=lambda qs, n, v: qs)},
            )
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(key="test.empty")

    def test_string_method_and_ordering_filter_in_filters_are_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(
                key="test.str_method",
                filters={"x": django_filters.CharFilter(method="filter_x")},
            )
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(
                key="test.bad_order",
                filters={"o": django_filters.OrderingFilter(fields=("name",))},
            )

    def test_descending_ordering_key_or_prefix_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(
                key="test.desc_order",
                orderings={"-score": OrderContribution(annotate=lambda qs, ctx: qs)},
            )
        with self.assertRaises(ImproperlyConfigured):
            FilterContribution(
                key="test.desc_prefix",
                prefix_orderings={
                    "-tag:": PrefixOrderContribution(resolve=lambda qs, s, ctx: None)
                },
            )

    def test_filter_name_clash_with_own_field_is_refused(self):
        contribution = FilterContribution(
            key="test.clash_own",
            filters={"name": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        with filter_contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_BaseCustomerFilter, contribution)

    def test_filter_name_clash_between_contributions_is_refused(self):
        first = FilterContribution(
            key="test.first",
            filters={"extra": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        second = FilterContribution(
            key="test.second",
            filters={"extra": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, first)
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_BaseCustomerFilter, second)

    def test_ordering_key_clash_with_own_or_other_contribution_is_refused(self):
        clash_own = FilterContribution(
            key="test.clash_o",
            orderings={"name": OrderContribution(annotate=lambda qs, ctx: qs)},
        )
        first = FilterContribution(
            key="test.order_a",
            orderings={"score": OrderContribution(annotate=lambda qs, ctx: qs)},
        )
        second = FilterContribution(
            key="test.order_b",
            orderings={"score": OrderContribution(annotate=lambda qs, ctx: qs)},
        )
        with filter_contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_BaseCustomerFilter, clash_own)
            filter_contributions.register(_BaseCustomerFilter, first)
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_BaseCustomerFilter, second)

    def test_subclasses_inherit_by_default_and_can_be_opted_out(self):
        inherited = FilterContribution(
            key="test.inherited",
            filters={
                "flag_a": django_filters.BooleanFilter(method=lambda qs, n, v: qs)
            },
        )
        exact_only = FilterContribution(
            key="test.exact",
            filters={
                "flag_b": django_filters.BooleanFilter(method=lambda qs, n, v: qs)
            },
        )
        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, inherited)
            filter_contributions.register(
                _BaseCustomerFilter, exact_only, subclasses=False
            )

            class _LateSubCustomerFilter(_BaseCustomerFilter):
                pass

            self.assertIn("flag_a", _BaseCustomerFilter.base_filters)
            self.assertIn("flag_b", _BaseCustomerFilter.base_filters)
            self.assertIn("flag_a", _SubCustomerFilter.base_filters)
            self.assertNotIn("flag_b", _SubCustomerFilter.base_filters)
            self.assertIn("flag_a", _LateSubCustomerFilter.base_filters)
            self.assertNotIn("flag_b", _LateSubCustomerFilter.base_filters)

        # Restored cleanly after override exits
        self.assertNotIn("flag_a", _BaseCustomerFilter.base_filters)
        self.assertNotIn("flag_b", _BaseCustomerFilter.base_filters)

    def test_filters_are_ordered_by_contribution_key(self):
        z_contrib = FilterContribution(
            key="z.last",
            filters={"z_field": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        a_contrib = FilterContribution(
            key="a.first",
            filters={"a_field": django_filters.CharFilter(method=lambda qs, n, v: qs)},
        )
        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, z_contrib)
            filter_contributions.register(_BaseCustomerFilter, a_contrib)
            keys = list(_BaseCustomerFilter.base_filters.keys())
            self.assertLess(keys.index("a_field"), keys.index("z_field"))


class FilterContributionExecutionTest(TestCase):
    def setUp(self):
        self.c_short = structure_factories.CustomerFactory(
            name="Al", domain="a.example"
        )
        self.c_medium = structure_factories.CustomerFactory(
            name="Beta", domain="b.example"
        )
        self.c_long = structure_factories.CustomerFactory(name="Charlie", domain="")

    def test_contributed_boolean_filter_handles_true_and_false(self):
        def filter_has_domain(qs, name, value):
            if value:
                return qs.exclude(domain="")
            return qs.filter(domain="")

        contribution = FilterContribution(
            key="test.has_domain",
            filters={
                "has_domain": django_filters.BooleanFilter(
                    widget=BooleanWidget,
                    method=filter_has_domain,
                    label="Has domain",
                )
            },
        )
        qs = structure_models.Customer.objects.all()
        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, contribution)

            fs_true = _BaseCustomerFilter(data={"has_domain": "true"}, queryset=qs)
            self.assertTrue(fs_true.is_valid(), fs_true.errors)
            self.assertEqual(
                set(fs_true.qs.values_list("pk", flat=True)),
                {self.c_short.pk, self.c_medium.pk},
            )

            fs_false = _BaseCustomerFilter(data={"has_domain": "false"}, queryset=qs)
            self.assertTrue(fs_false.is_valid(), fs_false.errors)
            self.assertEqual(
                set(fs_false.qs.values_list("pk", flat=True)),
                {self.c_long.pk},
            )

    def test_with_context_receives_request_user_and_view(self):
        seen = {}

        def filter_with_ctx(qs, name, value, ctx: FilterContext):
            seen["name"] = name
            seen["user"] = ctx.user
            seen["view"] = ctx.view
            return qs.filter(name=value)

        contribution = FilterContribution(
            key="test.ctx",
            filters={
                "exact_name": django_filters.CharFilter(
                    method=with_context(filter_with_ctx)
                )
            },
        )
        user = structure_factories.UserFactory(is_staff=True)
        sentinel_view = object()
        raw_req = APIRequestFactory().get("/", {"exact_name": "Beta"})
        drf_req = Request(raw_req, parser_context={"view": sentinel_view})
        drf_req.user = user

        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, contribution)
            fs = _BaseCustomerFilter(
                data={"exact_name": "Beta"},
                queryset=structure_models.Customer.objects.all(),
                request=drf_req,
            )
            self.assertTrue(fs.is_valid(), fs.errors)
            self.assertEqual([c.pk for c in fs.qs], [self.c_medium.pk])
            self.assertEqual(seen["name"], "exact_name")
            self.assertEqual(seen["user"], user)
            self.assertIs(seen["view"], sentinel_view)

    def test_contributed_static_ordering_with_null_order_smallest(self):
        def annotate_domain_len(qs, ctx):
            return qs.annotate(
                domain_len=Case(
                    When(domain="", then=Value(None)),
                    default=Length("name"),
                    output_field=IntegerField(),
                )
            )

        contribution = FilterContribution(
            key="test.domain_len",
            orderings={
                "domain_len": OrderContribution(
                    annotate=annotate_domain_len,
                    null_order="smallest",
                    label="Domain length",
                )
            },
        )
        qs = structure_models.Customer.objects.all()
        with filter_contributions.registry.override():
            filter_contributions.register(_BaseCustomerFilter, contribution)

            # Ascending with null_order="smallest": NULL first, then shortest -> longest
            fs_asc = _BaseCustomerFilter(data={"o": "domain_len"}, queryset=qs)
            self.assertTrue(fs_asc.is_valid(), fs_asc.errors)
            self.assertEqual(
                [c.name for c in fs_asc.qs],
                ["Charlie", "Al", "Beta"],
            )

            # Descending with null_order="smallest": longest -> shortest, then NULL last
            fs_desc = _BaseCustomerFilter(data={"o": "-domain_len"}, queryset=qs)
            self.assertTrue(fs_desc.is_valid(), fs_desc.errors)
            self.assertEqual(
                [c.name for c in fs_desc.qs],
                ["Beta", "Al", "Charlie"],
            )

            # OpenAPI exposes a single unified 'o' parameter including domain_len
            class _FakeView:
                filterset_class = _BaseCustomerFilter

                def get_queryset(self):
                    return structure_models.Customer.objects.none()

            class _FakeSchema:
                view = _FakeView()

            params = DjangoFilterExtension(
                DjangoFilterBackend()
            ).get_schema_operation_parameters(_FakeSchema())
            o_params = [p for p in params if p["name"] == "o"]
            self.assertEqual(len(o_params), 1)
            enum = o_params[0]["schema"]["items"]["enum"]
            self.assertIn("name", enum)
            self.assertIn("domain_len", enum)
            self.assertIn("-domain_len", enum)

    def test_contributed_ordering_filter_backend_handles_prefix_and_unknown_terms(self):
        def resolve_prefix(qs, suffix, ctx):
            if suffix not in ("a.example", "b.example"):
                return None
            alias = f"match_{suffix.replace('.', '_')}"
            return (
                qs.annotate(
                    **{
                        alias: Case(
                            When(domain=suffix, then=Value(1)),
                            default=Value(0),
                            output_field=IntegerField(),
                        )
                    }
                ),
                alias,
            )

        contribution = FilterContribution(
            key="test.domain_prefix",
            prefix_orderings={
                "domain:": PrefixOrderContribution(resolve=resolve_prefix)
            },
        )

        class _FakeView:
            filterset_class = _OrderlessCustomerFilter
            ordering_fields = ("name",)

        backend = ContributedOrderingFilter()
        qs = structure_models.Customer.objects.all()

        with filter_contributions.registry.override():
            filter_contributions.register(_OrderlessCustomerFilter, contribution)

            req = Request(APIRequestFactory().get("/", {"o": "-domain:b.example,name"}))
            result = list(backend.filter_queryset(req, qs, _FakeView()))
            self.assertEqual([c.name for c in result], ["Beta", "Al", "Charlie"])

            # Invalid suffix and bogus fields are silently ignored
            req_bad = Request(
                APIRequestFactory().get("/", {"o": "domain:invalid,bogus"})
            )
            result_bad = list(backend.filter_queryset(req_bad, qs, _FakeView()))
            self.assertEqual(len(result_bad), 3)

    def test_annotated_ordering_filter_survives_override_and_composes_with_contributions(
        self,
    ):
        def annotate_domain_len(qs, ctx):
            return qs.annotate(
                domain_len=Case(
                    When(domain="", then=Value(None)),
                    default=Length("name"),
                    output_field=IntegerField(),
                )
            )

        def annotate_name_len(qs, ctx):
            return qs.annotate(name_len=Length("name"))

        class _AnnotatedCustomerFilter(ContributedFilterSet):
            o = filter_contributions.AnnotatedOrderingFilter(
                fields=("name",),
                orderings={
                    "domain_len": OrderContribution(
                        annotate=annotate_domain_len,
                        null_order="smallest",
                        label="Domain length",
                    ),
                },
            )

            class Meta:
                model = structure_models.Customer
                fields = []

        qs = structure_models.Customer.objects.all()

        # Works inside registry.override() without any registered contributions.
        with filter_contributions.registry.override():
            fs_asc = _AnnotatedCustomerFilter(data={"o": "domain_len"}, queryset=qs)
            self.assertTrue(fs_asc.is_valid(), fs_asc.errors)
            self.assertEqual([c.name for c in fs_asc.qs], ["Charlie", "Al", "Beta"])

            # Clashes with own annotated ordering keys fail at registration.
            clashing = FilterContribution(
                key="test.clash",
                orderings={
                    "domain_len": OrderContribution(annotate=annotate_domain_len)
                },
            )
            with self.assertRaises(ImproperlyConfigured):
                filter_contributions.register(_AnnotatedCustomerFilter, clashing)

            # Composes seamlessly with additional contributed orderings.
            extra = FilterContribution(
                key="test.name_len",
                orderings={"name_len": OrderContribution(annotate=annotate_name_len)},
            )
            filter_contributions.register(_AnnotatedCustomerFilter, extra)

            fs_own = _AnnotatedCustomerFilter(data={"o": "-domain_len"}, queryset=qs)
            self.assertTrue(fs_own.is_valid(), fs_own.errors)
            self.assertEqual([c.name for c in fs_own.qs], ["Beta", "Al", "Charlie"])

            fs_extra = _AnnotatedCustomerFilter(data={"o": "name_len"}, queryset=qs)
            self.assertTrue(fs_extra.is_valid(), fs_extra.errors)
            self.assertEqual([c.name for c in fs_extra.qs], ["Al", "Beta", "Charlie"])
