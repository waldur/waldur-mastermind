"""A filter de-duplicates exactly when its lookup can repeat a row.

django-filter's MultipleChoiceFilter (and ModelMultipleChoiceFilter) wraps the
whole list query in SELECT DISTINCT unless told otherwise. On a lookup that
joins no to-many relation that removes nothing, and over a list's serialized
row it can cost seconds per request: it took the proposal list from 0.4 s to
14 s. The other way round, a lookup through a reverse FK or a many-to-many
without it lists a row once per match, which a choice filter's DISTINCT used
to hide whenever the two were combined.

The test covers every FilterSet of every waldur app, wherever it is defined:
those reachable from a route, and those of any module that defines one (some
are imported only lazily, e.g. for reports). A FilterSet without
``Meta.model`` is checked against the model of the views that use it. Method
filters build their own queryset and django-filter applies no distinct to
them, so they are out of its reach.
"""

import collections
import importlib
import os

import django_filters
from django.apps import apps
from django.test import SimpleTestCase
from django.urls import get_resolver

from waldur_core.core.tests.test_actions_permission import iter_routes
from waldur_core.structure import models as structure_models

SKIPPED_DIRS = {"tests", "migrations", "__pycache__"}


def _field(model, name):
    return next((f for f in model._meta.get_fields() if f.name == name), None)


def _is_to_many(field):
    return field.is_relation and (field.one_to_many or field.many_to_many)


def _through(field):
    """The table a many-to-many relation goes through: on the relation for
    the reverse side, on its remote end for the forward one."""
    return getattr(field, "through", None) or field.remote_field.through


def crosses_to_many(model, field_name):
    """Whether the lookup path ``field_name`` follows a reverse FK or a
    many-to-many relation, the only joins that can repeat a row; None when
    the path cannot be read from the models (an annotation, a generic FK)."""
    for part in field_name.split("__"):
        field = _field(model, part)
        if field is None:
            return None
        if not field.is_relation:
            return False
        if _is_to_many(field):
            return True
        model = field.related_model
        if model is None:
            return None
    return False


def repeats_rows(model, flt):
    """Whether ``flt`` can match a row more than once.

    A lookup through a to-many relation can, with one exception: an exact
    match on a unique field of the model right behind the one to-many hop
    (``organization_groups__uuid``) matches one related row at most, as long
    as the hop links a pair of rows once: a reverse foreign key, or a
    many-to-many through Django's own table. A through model of its own may
    link the pair twice (an instance with two ports in one subnet). Several
    values (a choice filter, ``__in``), a field that is not unique, or one
    more relation behind the hop (``ports__security_groups__uuid``: two
    ports, one group) all can."""
    to_many = crosses_to_many(model, flt.field_name)
    if (
        not to_many
        or isinstance(flt, django_filters.MultipleChoiceFilter)
        or flt.lookup_expr != "exact"
    ):
        return to_many
    *relations, last = flt.field_name.split("__")
    for position, part in enumerate(relations):
        field = _field(model, part)
        if _is_to_many(field) != (position == len(relations) - 1):
            return True
        if field.many_to_many and not _through(field)._meta.auto_created:
            return True
        model = field.related_model
    if not relations:
        return True
    terminal = _field(model, last)
    return terminal is None or terminal.is_relation or not terminal.unique


def _modules_defining_filtersets(app_config):
    """Dotted names of the app's modules, outside tests and migrations, whose
    source mentions FilterSet. Module names are computed from the app's
    path, so no app is imported by name here."""
    for root, dirs, files in os.walk(app_config.path):
        dirs[:] = [
            d
            for d in dirs
            if d not in SKIPPED_DIRS
            and os.path.exists(os.path.join(root, d, "__init__.py"))
        ]
        relative = os.path.relpath(root, app_config.path)
        package = app_config.name
        if relative != os.curdir:
            package += "." + relative.replace(os.sep, ".")
        for filename in files:
            if not filename.endswith(".py"):
                continue
            with open(os.path.join(root, filename), encoding="utf-8") as source:
                if "FilterSet" not in source.read():
                    continue
            stem = filename[: -len(".py")]
            yield package if stem == "__init__" else f"{package}.{stem}"


def _subclasses(cls):
    for subclass in cls.__subclasses__():
        yield subclass
        yield from _subclasses(subclass)


def filterset_models():
    """{FilterSet: models it filters} for every FilterSet of a waldur app."""
    models = collections.defaultdict(set)
    for callback, _ in iter_routes(get_resolver().url_patterns):
        view = getattr(callback, "cls", None)
        filterset = getattr(view, "filterset_class", None)
        queryset = getattr(view, "queryset", None)
        if filterset is not None and queryset is not None:
            models[filterset].add(queryset.model)

    for app_config in apps.get_app_configs():
        if app_config.name.startswith("waldur"):
            for name in _modules_defining_filtersets(app_config):
                importlib.import_module(name)

    for filterset in _subclasses(django_filters.FilterSet):
        module = filterset.__module__
        if not module.startswith("waldur") or ".tests." in module:
            continue
        if filterset._meta.model is not None:
            models[filterset].add(filterset._meta.model)
    return {
        filterset: found
        for filterset, found in models.items()
        if filterset.__module__.startswith("waldur")
        and ".tests." not in filterset.__module__
    }


def field_filters(filtersets):
    """(name, filter, model) for every filter of a model field."""
    for filterset, models in filtersets.items():
        for name, flt in filterset.base_filters.items():
            if flt.method is not None or isinstance(flt, django_filters.OrderingFilter):
                continue
            for model in models:
                yield f"{filterset.__module__}.{filterset.__name__}.{name}", flt, model


def needless_distinct(filtersets):
    """Choice filters that add DISTINCT to a lookup no row can repeat on."""
    return sorted(
        {
            name
            for name, flt, model in field_filters(filtersets)
            if isinstance(flt, django_filters.MultipleChoiceFilter)
            and flt.distinct
            and crosses_to_many(model, flt.field_name) is False
        }
    )


def missing_distinct(filtersets):
    """Filters whose lookup can repeat a row and that do not de-duplicate."""
    return sorted(
        {
            name
            for name, flt, model in field_filters(filtersets)
            if not flt.distinct and not flt.exclude and repeats_rows(model, flt)
        }
    )


class FilterDistinctTest(SimpleTestCase):
    maxDiff = None

    def test_filtersets_are_found(self):
        # The discovery has to reach the apps outside waldur_core, the lazily
        # imported ones included, or the checks below pass vacuously.
        modules = {filterset.__module__ for filterset in filterset_models()}
        for module in (
            "waldur_core.structure.filters",
            "waldur_mastermind.marketplace.resources.filters",
            "waldur_mastermind.proposal.filters",
            "waldur_openstack.filters",
            "waldur_openstack.instance_reports",
        ):
            self.assertIn(module, modules)

    def test_filters_on_single_valued_lookups_skip_distinct(self):
        # Pass distinct=False: no row can repeat, and the DISTINCT over the
        # whole list query is what costs.
        self.assertEqual(needless_distinct(filterset_models()), [])

    def test_filters_through_to_many_lookups_deduplicate(self):
        # Pass distinct=True, or make it a method filter that narrows by an
        # id__in subquery when the list is costly to de-duplicate.
        self.assertEqual(missing_distinct(filterset_models()), [])


class ExampleCustomerFilter(django_filters.FilterSet):
    # Single-valued: a column, and a column behind a forward FK.
    name = django_filters.MultipleChoiceFilter(choices=[("a", "a")])
    checklist = django_filters.MultipleChoiceFilter(
        field_name="project_metadata_checklist__name",
        choices=[("a", "a")],
        distinct=False,
    )
    # Through a many-to-many: several groups, or several names, can match.
    group_uuid = django_filters.MultipleChoiceFilter(
        field_name="organization_groups__uuid", choices=[("a", "a")], distinct=False
    )
    group_name = django_filters.CharFilter(
        field_name="organization_groups__name", lookup_expr="icontains"
    )
    # Through a reverse FK and on to a forward one: two projects, one type.
    project_type = django_filters.UUIDFilter(field_name="projects__type__uuid")
    # One group at most has this UUID, and the customer is in it once.
    one_group = django_filters.UUIDFilter(field_name="organization_groups__uuid")
    any_group = django_filters.BaseInFilter(field_name="organization_groups__uuid")
    deduplicated = django_filters.CharFilter(
        field_name="organization_groups__name", distinct=True
    )

    class Meta:
        model = structure_models.Customer
        fields = []


class FilterDistinctCheckTest(SimpleTestCase):
    """The checks tell either mistake apart on a FilterSet of their own."""

    filtersets = {ExampleCustomerFilter: {structure_models.Customer}}
    prefix = f"{__name__}.ExampleCustomerFilter."

    def test_needless_distinct(self):
        self.assertEqual(needless_distinct(self.filtersets), [self.prefix + "name"])

    def test_missing_distinct(self):
        self.assertEqual(
            missing_distinct(self.filtersets),
            [
                self.prefix + name
                for name in ("any_group", "group_name", "group_uuid", "project_type")
            ],
        )
