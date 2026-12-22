from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.test import APIRequestFactory

from waldur_core.core import contributions
from waldur_core.core import serializers as core_serializers
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories


class ProjectRowSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
):
    class Meta:
        model = structure_models.Project
        fields = ("uuid", "name")


class CustomerRowSerializer(
    core_serializers.RestrictedSerializerMixin,
    core_serializers.AugmentedSerializerMixin,
    serializers.ModelSerializer,
):
    projects = ProjectRowSerializer(many=True, read_only=True)

    class Meta:
        model = structure_models.Customer
        fields = ("uuid", "name", "projects")


class CustomerRowSubclassSerializer(CustomerRowSerializer):
    pass


class CustomerSlotSerializer(
    core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
):
    # "projects" is a reverse relation the serializer only lists: a slot.
    class Meta:
        model = structure_models.Customer
        fields = ("uuid", "projects", "name")


class Recorder:
    """A loader that remembers what it was asked for."""

    def __init__(self, values):
        self.values = values
        self.calls = []

    def __call__(self, objects, ctx):
        self.calls.append(sorted(obj.pk for obj in objects))
        return {obj.pk: self.values[obj.pk] for obj in objects if obj.pk in self.values}


def make_context(query=""):
    request = Request(APIRequestFactory().get(f"/{query}"))
    return {"request": request}


class ContributionRenderingTest(TestCase):
    def setUp(self):
        self.customers = [
            structure_factories.CustomerFactory(name=f"c{i}") for i in range(3)
        ]
        self.customers_qs = structure_models.Customer.objects.filter(
            pk__in=[c.pk for c in self.customers]
        ).order_by("name")
        self.recorder = Recorder(
            {c.pk: f"value-{c.name}" for c in self.customers[:2]}  # c2 has none
        )
        self.contribution = contributions.Contribution(
            key="test.label",
            load=self.recorder,
            fields={
                "label": contributions.Projection(
                    serializers.CharField(read_only=True), default="none"
                ),
                "label_length": contributions.Projection(
                    serializers.IntegerField(read_only=True), get=len
                ),
            },
        )
        self.registry = contributions.registry.override()
        self.registry.__enter__()
        self.addCleanup(self.registry.__exit__, None, None, None)
        contributions.register(CustomerRowSerializer, self.contribution)

    def render_list(self, query="", serializer_class=CustomerRowSerializer):
        return serializer_class(
            list(self.customers_qs), many=True, context=make_context(query)
        ).data

    def test_a_page_is_loaded_with_one_call(self):
        data = self.render_list()

        self.assertEqual(self.recorder.calls, [sorted(c.pk for c in self.customers)])
        self.assertEqual(
            [(row["label"], row["label_length"]) for row in data],
            [("value-c0", 8), ("value-c1", 8), ("none", None)],
        )

    def test_a_missing_row_shows_the_default_without_another_load(self):
        self.render_list()

        self.assertEqual(len(self.recorder.calls), 1)

    def test_a_detail_view_loads_its_one_object(self):
        data = CustomerRowSerializer(self.customers[0], context=make_context()).data

        self.assertEqual(data["label"], "value-c0")
        self.assertEqual(self.recorder.calls, [[self.customers[0].pk]])

    def test_fields_left_out_by_the_field_parameter_load_nothing(self):
        data = self.render_list("?field=uuid&field=name")

        self.assertEqual(self.recorder.calls, [])
        self.assertNotIn("label", data[0])

    def test_one_requested_field_loads_the_contribution_once(self):
        data = self.render_list("?field=uuid&field=label_length")

        self.assertEqual(len(self.recorder.calls), 1)
        self.assertEqual(set(data[0]), {"uuid", "label_length"})

    def test_an_invisible_contribution_loads_nothing_and_shows_defaults(self):
        with contributions.registry.override():
            contributions.register(
                CustomerRowSubclassSerializer,
                contributions.Contribution(
                    key="test.hidden",
                    load=self.recorder,
                    visible=lambda ctx: False,
                    fields={
                        "hidden": contributions.Projection(
                            serializers.BooleanField(read_only=True), default=False
                        )
                    },
                ),
            )
            data = self.render_list(
                "?field=hidden", serializer_class=CustomerRowSubclassSerializer
            )

        self.assertEqual(self.recorder.calls, [])
        self.assertEqual([row["hidden"] for row in data], [False] * 3)

    def test_a_subclass_inherits_the_contribution(self):
        data = self.render_list(serializer_class=CustomerRowSubclassSerializer)

        self.assertEqual(data[0]["label"], "value-c0")

    def test_a_direct_to_representation_call_loads_the_object_alone(self):
        serializer = CustomerRowSerializer(context=make_context())

        data = serializer.to_representation(self.customers[1])

        self.assertEqual(data["label"], "value-c1")
        self.assertEqual(self.recorder.calls, [[self.customers[1].pk]])

    def test_nested_objects_are_loaded_across_the_whole_page(self):
        projects = [
            structure_factories.ProjectFactory(customer=customer)
            for customer in self.customers
            for _ in range(2)
        ]
        project_recorder = Recorder({p.pk: p.name.upper() for p in projects})
        contributions.register(
            ProjectRowSerializer,
            contributions.Contribution(
                key="test.project_label",
                load=project_recorder,
                fields={
                    "shout": contributions.Projection(
                        serializers.CharField(read_only=True)
                    )
                },
            ),
        )

        data = self.render_list()

        self.assertEqual(project_recorder.calls, [sorted(p.pk for p in projects)])
        self.assertEqual(
            {p["shout"] for row in data for p in row["projects"]},
            {p.name.upper() for p in projects},
        )

    def test_preload_serves_serializers_built_one_object_at_a_time(self):
        context = make_context()
        contributions.preload(CustomerRowSerializer, self.customers, context)

        labels = [
            CustomerRowSerializer(customer, context=context).data["label"]
            for customer in self.customers
        ]

        self.assertEqual(self.recorder.calls, [sorted(c.pk for c in self.customers)])
        self.assertEqual(labels, ["value-c0", "value-c1", "none"])

    def test_the_contributed_field_keeps_its_own_class(self):
        fields = CustomerRowSerializer(context=make_context()).fields

        self.assertIs(type(fields["label"]), serializers.CharField)


class ContributionRegistrationTest(TestCase):
    def contribution(self, key="test.x", name="x", field=None):
        return contributions.Contribution(
            key=key,
            load=lambda objects, ctx: {},
            fields={
                name: contributions.Projection(
                    field or serializers.CharField(read_only=True)
                )
            },
        )

    def test_a_writable_field_is_refused(self):
        with self.assertRaises(ImproperlyConfigured):
            self.contribution(field=serializers.CharField())

    def test_a_declared_name_is_refused(self):
        with contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                contributions.register(
                    CustomerRowSerializer, self.contribution(name="projects")
                )

    def test_two_contributions_of_one_name_are_refused(self):
        with contributions.registry.override():
            contributions.register(CustomerRowSerializer, self.contribution("a.x"))
            with self.assertRaises(ImproperlyConfigured):
                contributions.register(
                    CustomerRowSubclassSerializer, self.contribution("b.x")
                )

    def test_fields_are_ordered_by_contribution_key(self):
        with contributions.registry.override():
            contributions.register(
                CustomerRowSerializer, self.contribution("b.second", "second")
            )
            contributions.register(
                CustomerRowSerializer, self.contribution("a.first", "first")
            )
            fields = list(CustomerRowSerializer(context=make_context()).fields)

        self.assertEqual(fields[-2:], ["first", "second"])

    def test_a_listed_reverse_relation_is_a_slot_filled_in_place(self):
        with contributions.registry.override():
            contributions.register(
                CustomerSlotSerializer, self.contribution(name="projects")
            )
            fields = CustomerSlotSerializer(context=make_context()).fields

            self.assertEqual(list(fields), ["uuid", "projects", "name"])
            self.assertTrue(fields["projects"].read_only)
            self.assertIsInstance(fields["projects"], serializers.CharField)

    def test_a_listed_model_field_is_refused(self):
        with contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                contributions.register(
                    CustomerSlotSerializer, self.contribution(name="name")
                )

    def test_a_contribution_can_leave_subclasses_out(self):
        with contributions.registry.override():
            contributions.register(
                CustomerRowSerializer, self.contribution(), subclasses=False
            )
            own = CustomerRowSerializer(context=make_context()).fields
            subclass = CustomerRowSubclassSerializer(context=make_context()).fields

        self.assertIn("x", own)
        self.assertNotIn("x", subclass)


class BatchFieldsTest(TestCase):
    def setUp(self):
        self.customers = [
            structure_factories.CustomerFactory(name=f"b{i}") for i in range(3)
        ]

    def test_plain_serializer_with_batch_fields_mixin_loads_in_one_call(self):
        recorder = Recorder(
            {self.customers[0].pk: "alpha", self.customers[1].pk: "beta"}
        )

        class _PlainCustomerSerializer(
            core_serializers.RestrictedSerializerMixin,
            contributions.BatchFieldsMixin,
            serializers.ModelSerializer,
        ):
            batch_fields = (
                contributions.FieldBatch(
                    key="summary",
                    load=recorder,
                    fields={
                        "summary": contributions.Projection(
                            serializers.CharField(read_only=True), default="empty"
                        ),
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid", "name")

        data = _PlainCustomerSerializer(
            self.customers, many=True, context=make_context()
        ).data

        self.assertEqual(recorder.calls, [sorted(c.pk for c in self.customers)])
        self.assertEqual([row["summary"] for row in data], ["alpha", "beta", "empty"])

        # Omitting the batch field via ?field= skips the loader.
        recorder.calls.clear()
        slim = _PlainCustomerSerializer(
            self.customers, many=True, context=make_context("?field=uuid")
        ).data
        self.assertEqual(recorder.calls, [])
        self.assertNotIn("summary", slim[0])

    def test_batch_fields_survive_override_and_compose_with_registered_contributions(
        self,
    ):
        own_recorder = Recorder({self.customers[0].pk: "own"})
        ext_recorder = Recorder({self.customers[0].pk: "ext"})

        class _BaseBatchSerializer(
            core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
        ):
            batch_fields = (
                contributions.FieldBatch(
                    key="own",
                    load=own_recorder,
                    fields={
                        "own_field": contributions.Projection(
                            serializers.CharField(read_only=True), default=""
                        ),
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid", "name")

        class _SubBatchSerializer(_BaseBatchSerializer):
            batch_fields = (
                contributions.FieldBatch(
                    key="sub",
                    load=lambda objects, ctx: {o.pk: len(o.name) for o in objects},
                    fields={
                        "sub_len": contributions.Projection(
                            serializers.IntegerField(read_only=True), default=0
                        ),
                    },
                ),
            )

        ext = contributions.Contribution(
            key="ext.extra",
            load=ext_recorder,
            fields={
                "ext_field": contributions.Projection(
                    serializers.CharField(read_only=True), default=""
                ),
            },
        )

        with contributions.registry.override():
            contributions.register(_BaseBatchSerializer, ext)
            data = _SubBatchSerializer(
                self.customers, many=True, context=make_context()
            ).data
            self.assertEqual(data[0]["own_field"], "own")
            self.assertEqual(data[0]["sub_len"], 2)
            self.assertEqual(data[0]["ext_field"], "ext")

        # After override exits, external contribution is gone but own batch_fields stay.
        after = _SubBatchSerializer(
            self.customers, many=True, context=make_context()
        ).data
        self.assertEqual(after[0]["own_field"], "own")
        self.assertEqual(after[0]["sub_len"], 2)
        self.assertNotIn("ext_field", after[0])

    def test_subclass_may_override_inherited_batch_field_by_key(self):
        class _Base(contributions.BatchFieldsMixin, serializers.ModelSerializer):
            batch_fields = (
                contributions.FieldBatch(
                    key="label",
                    load=lambda objects, ctx: {o.pk: f"base-{o.name}" for o in objects},
                    fields={
                        "label": contributions.Projection(
                            serializers.CharField(read_only=True)
                        ),
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid",)

        class _Sub(_Base):
            batch_fields = (
                contributions.FieldBatch(
                    key="label",
                    load=lambda objects, ctx: {o.pk: f"sub-{o.name}" for o in objects},
                    fields={
                        "label": contributions.Projection(
                            serializers.CharField(read_only=True)
                        ),
                    },
                ),
            )

        base_data = _Base(self.customers, many=True, context=make_context()).data
        sub_data = _Sub(self.customers, many=True, context=make_context()).data
        self.assertEqual(
            [row["label"] for row in base_data], ["base-b0", "base-b1", "base-b2"]
        )
        self.assertEqual(
            [row["label"] for row in sub_data], ["sub-b0", "sub-b1", "sub-b2"]
        )

    def test_preload_loads_batch_fields(self):
        recorder = Recorder({c.pk: f"pre-{c.name}" for c in self.customers})

        class _PreloadBatchSerializer(
            contributions.BatchFieldsMixin, serializers.ModelSerializer
        ):
            batch_fields = (
                contributions.FieldBatch(
                    key="pre",
                    load=recorder,
                    fields={
                        "tag": contributions.Projection(
                            serializers.CharField(read_only=True)
                        )
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid",)

        ctx = make_context()
        contributions.preload(_PreloadBatchSerializer, self.customers, ctx)
        tags = [
            _PreloadBatchSerializer(c, context=ctx).data["tag"] for c in self.customers
        ]

        self.assertEqual(recorder.calls, [sorted(c.pk for c in self.customers)])
        self.assertEqual(tags, ["pre-b0", "pre-b1", "pre-b2"])

    def test_batch_fields_clashes_raise_improperly_configured(self):
        class _DeclaredClashSerializer(
            contributions.BatchFieldsMixin, serializers.ModelSerializer
        ):
            batch_fields = (
                contributions.FieldBatch(
                    key="dup",
                    load=lambda objects, ctx: {},
                    fields={
                        "name": contributions.Projection(
                            serializers.CharField(read_only=True)
                        )
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid", "name")

        with self.assertRaises(ImproperlyConfigured):
            _DeclaredClashSerializer(context=make_context()).fields

        class _CrossClashSerializer(
            core_serializers.AugmentedSerializerMixin, serializers.ModelSerializer
        ):
            batch_fields = (
                contributions.FieldBatch(
                    key="same_key",
                    load=lambda objects, ctx: {},
                    fields={
                        "same_field": contributions.Projection(
                            serializers.CharField(read_only=True)
                        )
                    },
                ),
            )

            class Meta:
                model = structure_models.Customer
                fields = ("uuid",)

        with contributions.registry.override():
            with self.assertRaises(ImproperlyConfigured):
                contributions.register(
                    _CrossClashSerializer,
                    contributions.Contribution(
                        key="other.key",
                        load=lambda objects, ctx: {},
                        fields={
                            "same_field": contributions.Projection(
                                serializers.CharField(read_only=True)
                            )
                        },
                    ),
                )
            with self.assertRaises(ImproperlyConfigured):
                contributions.register(
                    _CrossClashSerializer,
                    contributions.Contribution(
                        key="same_key",
                        load=lambda objects, ctx: {},
                        fields={
                            "other_field": contributions.Projection(
                                serializers.CharField(read_only=True)
                            )
                        },
                    ),
                )
