"""Unit tests for ``waldur_core.core.tests.query_guardrails``."""

import pytest
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from rest_framework import serializers

from waldur_core.core.tests.query_guardrails import (
    BASELINE_PATH,
    NPlusOne,
    NPlusOneError,
    _main_table,
    check_n_plus_one,
    detect_n_plus_one,
    load_baseline,
)
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.tests import factories


@pytest.fixture(autouse=True)
def _n_plus_one_guard():
    """Turn off the guard of conftest.py: these tests repeat queries on purpose."""


class ProjectNameSerializer(serializers.Serializer):
    name = serializers.CharField()
    customer_name = serializers.CharField(source="customer.name")


class CustomerProjectsSerializer(serializers.Serializer):
    projects = ProjectNameSerializer(many=True)


class ContentTypeReader(serializers.Serializer):
    model = serializers.SerializerMethodField()

    def get_model(self, obj):
        return ContentType.objects.filter(pk=obj.pk).first()


PROJECT_KEY = "core.ProjectNameSerializer structure_customer"


class DetectNPlusOneTest(TestCase):
    def setUp(self):
        self.projects = factories.ProjectFactory.create_batch(2)

    def detect(self, serializer_class, queryset):
        with detect_n_plus_one() as findings:
            serializer_class(queryset, many=True).data
        return findings

    def test_a_relation_loaded_per_row_is_found(self):
        findings = self.detect(ProjectNameSerializer, Project.objects.all())

        self.assertEqual(list(findings), [PROJECT_KEY])

    def test_a_preloaded_relation_is_not_found(self):
        for queryset in (
            Project.objects.select_related("customer"),
            Project.objects.prefetch_related("customer"),
        ):
            self.assertEqual(self.detect(ProjectNameSerializer, queryset), {})

    def test_a_single_row_is_not_found(self):
        queryset = Project.objects.filter(pk=self.projects[0].pk)

        self.assertEqual(self.detect(ProjectNameSerializer, queryset), {})

    def test_a_nested_list_loaded_per_row_belongs_to_the_outer_list(self):
        findings = self.detect(CustomerProjectsSerializer, Customer.objects.all())

        self.assertIn("core.CustomerProjectsSerializer structure_project", findings)

    def test_a_query_of_single_row_nested_lists_belongs_to_the_nested_list(self):
        # One project per customer: only the outer list repeats the query.
        queryset = Customer.objects.prefetch_related("projects")
        with detect_n_plus_one() as findings:
            customers = list(queryset)
            for customer in customers:
                for project in customer.projects.all():
                    project._state.fields_cache.clear()
            CustomerProjectsSerializer(customers, many=True).data

        self.assertEqual(list(findings), [PROJECT_KEY])

    def test_per_process_caches_are_ignored(self):
        self.assertEqual(self.detect(ContentTypeReader, Project.objects.all()), {})

    def test_the_serializer_is_restored(self):
        original = serializers.ListSerializer.to_representation
        with detect_n_plus_one():
            pass

        self.assertIs(serializers.ListSerializer.to_representation, original)


class CheckNPlusOneTest(TestCase):
    finding = NPlusOne("app.Serializer", "app_table", "SELECT 1", ("app/views.py:1 f",))

    def test_an_unknown_finding_fails_and_says_where(self):
        with self.assertRaises(NPlusOneError) as raised:
            check_n_plus_one([self.finding], baseline=())

        self.assertIn("app.Serializer app_table", str(raised.exception))
        self.assertIn("app/views.py:1 f", str(raised.exception))

    def test_a_known_finding_passes(self):
        check_n_plus_one([self.finding], baseline={"app.Serializer app_table"})

    def test_the_main_table_is_not_that_of_a_subquery(self):
        sql = 'SELECT (SELECT COUNT(*) FROM "b" WHERE "b"."x" = "a"."x") FROM "a"'

        self.assertEqual(_main_table(sql), "a")

    def test_the_baseline_is_sorted_without_duplicates(self):
        # As two branches adding a line each then rarely conflict.
        lines = [
            line
            for line in BASELINE_PATH.read_text().splitlines()
            if not line.startswith("#")
        ]

        self.assertEqual(lines, sorted(load_baseline()))
