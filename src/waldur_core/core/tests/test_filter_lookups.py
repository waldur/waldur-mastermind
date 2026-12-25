"""Every filter and ordering of every list route builds its query.

A filterset names its lookups as strings -- a filter's ``field_name``, the
``Q()`` inside a ``method=``, the pairs of an ordering filter -- so nothing
checks them until a request builds the query. A path through a Python property
(``user__full_name``), a field that was renamed or an annotation the view does
not add answers that request with a 500 (``FieldError``); an expression the
database cannot run does the same (``ProgrammingError``).

For each list route the test lists as staff, through the route's own view,
once per filter with a value of its type and once per ordering key each way --
of a filterset's ordering filter and of DRF's ``OrderingFilter`` -- so the
view's annotations and its other filter backends take part as they do in a
real request. Either error fails the test. The tables are empty, so a nested
route whose parent is not found, or a value a filter rejects (a choice of a
model, a URL of another view), leaves that case unchecked rather than failing.
"""

import uuid
from typing import Any

import django_filters
from django.core.exceptions import FieldError
from django.db import ProgrammingError, transaction
from django.urls import NoReverseMatch, get_resolver, reverse
from rest_framework import status, test
from rest_framework.filters import OrderingFilter as DRFOrderingFilter
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request

from waldur_core.core import filters as core_filters
from waldur_core.core.tests.test_actions_permission import iter_routes
from waldur_core.structure.tests import factories as structure_factories

# Lookups known to be broken, each under the issue that fixes it. An entry is
# "<module>.<View> ?<param>" (an ordering: "?o=<key>"), or "<module>.<View>"
# for a list that fails without parameters, as the failure lists it. Remove the entry with the fix: the test fails on an entry that no longer
# breaks, so that the list only shrinks.
KNOWN_BROKEN: set[str] = set()


def list_routes():
    """(callback, URL kwargs) of each list route, once per view."""
    seen = set()
    for callback, url_kwargs in iter_routes(get_resolver().url_patterns):
        cls = getattr(callback, "cls", None)
        actions = getattr(callback, "actions", None) or {}
        if (
            actions.get("get") != "list"
            or not (isinstance(cls, type) and issubclass(cls, GenericAPIView))
            or cls in seen
        ):
            continue
        seen.add(cls)
        yield callback, url_kwargs - {"format"}


def filterset_of(view, queryset):
    for backend_class in view.filter_backends:
        backend = backend_class()
        if hasattr(backend, "get_filterset_class"):
            filterset_class = backend.get_filterset_class(view, queryset)
            if filterset_class is not None:
                return filterset_class(data={}, queryset=queryset)
    return None


def drf_ordering_cases(view, queryset):
    """(label, query params) for each key of DRF's OrderingFilter, each way."""
    for backend_class in view.filter_backends:
        if isinstance(backend_class, type) and issubclass(
            backend_class, DRFOrderingFilter
        ):
            backend = backend_class()
            param = backend.ordering_param
            context = {"request": view.request}
            for field, _label in backend.get_valid_fields(queryset, view, context):
                for value in (field, "-" + field):
                    yield f"?{param}={value}", {param: value}


def sample_value(f):
    """A value the filter accepts, or None to leave it untested."""
    if isinstance(f, core_filters.URLFilter):
        try:
            return "http://testserver" + reverse(
                f.view_name, kwargs={f.lookup_field: uuid.uuid4().hex}
            )
        except NoReverseMatch:
            return None
    if isinstance(f, django_filters.UUIDFilter):
        return uuid.uuid4().hex
    if isinstance(f, core_filters.IPAddressFilter):
        return "192.0.2.1"
    if isinstance(f, django_filters.BooleanFilter):
        return "true"
    if isinstance(
        f,
        (
            django_filters.DateTimeFilter,
            django_filters.IsoDateTimeFilter,
            django_filters.DateTimeFromToRangeFilter,
            django_filters.IsoDateTimeFromToRangeFilter,
        ),
    ):
        return "2020-01-01T00:00:00"
    if isinstance(f, (django_filters.DateFilter, django_filters.DateFromToRangeFilter)):
        return "2020-01-01"
    if isinstance(f, (django_filters.NumberFilter, django_filters.RangeFilter)):
        return "1"
    if isinstance(
        f, (django_filters.ChoiceFilter, django_filters.MultipleChoiceFilter)
    ):
        choices: Any = f.extra.get("choices") or ()
        choices = list(choices() if callable(choices) else choices)
        # Grouped choices nest a list of pairs under a group label.
        while choices and isinstance(choices[0][1], (list, tuple)):
            choices = list(choices[0][1])
        return str(choices[0][0]) if choices else None
    if isinstance(
        f, django_filters.ModelChoiceFilter | django_filters.ModelMultipleChoiceFilter
    ):
        return None
    return "x"


def cases(filterset):
    """(label, query params) for each filter and each ordering key.

    The label leaves out the sample value, which may be random, so that it can
    be listed in KNOWN_BROKEN.
    """
    for name, f in filterset.filters.items():
        if isinstance(f, django_filters.OrderingFilter):
            for key in f.param_map:
                for value in (key, "-" + key):
                    yield f"?{name}={value}", {name: value}
            continue
        value = sample_value(f)
        if value is None:
            continue
        suffixes = getattr(f.field.widget, "suffixes", None)
        if suffixes:
            yield (
                f"?{name}_{suffixes[0]}",
                {f"{name}_{suffix}": value for suffix in suffixes if suffix},
            )
        else:
            yield f"?{name}", {name: value}


class FilterLookupsTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.factory = test.APIRequestFactory()

    def get(self, callback, url_kwargs, params):
        """The response of the route, then its filtered queryset run for a row.

        With empty tables the response alone may never run the list's query:
        a count leaves out an annotation nothing filters on, and an empty page
        is not fetched. Running the query makes the database plan it, which is
        where an expression it cannot run fails, rows or not.
        """
        request = self.factory.get("/", params)
        test.force_authenticate(request, user=self.staff)
        # A savepoint per query: one the database rejects must not leave the
        # test's transaction aborted for the cases after it.
        with transaction.atomic():
            response = callback(request, **url_kwargs)
        if response.status_code == status.HTTP_200_OK:
            view = self.view(callback, url_kwargs, params)
            with transaction.atomic():
                list(view.filter_queryset(view.get_queryset())[:1])
        return response

    def view(self, callback, url_kwargs, params):
        """The route's view, set up for a list request with these parameters."""
        cls = callback.cls
        view = cls(**(getattr(callback, "initkwargs", None) or {}))
        request = Request(self.factory.get("/", params))
        request.user = self.staff
        view.request = request
        view.action_map = callback.actions
        view.action = "list"
        view.args = ()
        view.kwargs = url_kwargs
        view.format_kwarg = None
        view.headers = {}
        return view

    def cases(self, callback, url_kwargs):
        """The route's cases, from its filters as for a request without parameters."""
        view = self.view(callback, url_kwargs, {})
        queryset = view.get_queryset()
        filterset = filterset_of(view, queryset)
        # A view with both orderings on one parameter yields its keys once.
        return dict(
            [
                *(cases(filterset) if filterset is not None else ()),
                *drf_ordering_cases(view, queryset),
            ]
        ).items()

    def broken_lookups(self):
        """{"<module>.<View> ?<param>": error} and the number of cases checked."""
        broken, checked = {}, 0
        for callback, url_names in list_routes():
            # A nested route's parent: an unknown UUID. A view that looks it up
            # answers 404, and its cases go unchecked.
            url_kwargs = {name: uuid.uuid4().hex for name in url_names}
            cls = callback.cls
            name = f"{cls.__module__}.{cls.__name__}"
            try:
                route_cases = self.cases(callback, url_kwargs)
            except FieldError as e:
                broken[name] = str(e).splitlines()[0][:200]
                continue
            except Exception:  # noqa: S112 - cannot list without a real parent
                continue
            for label, params in route_cases:
                key = f"{name} {label}"
                try:
                    response = self.get(callback, url_kwargs, params)
                except (FieldError, ProgrammingError) as e:
                    broken[key] = str(e).splitlines()[0][:200]
                except Exception:  # noqa: S112 - fails for a reason of its own
                    continue
                else:
                    checked += response.status_code == status.HTTP_200_OK
        return broken, checked

    def test_every_filter_and_ordering_builds_its_query(self):
        broken, checked = self.broken_lookups()
        # Guards against the walk silently checking nothing.
        self.assertGreater(checked, 1000)
        new = {key: error for key, error in broken.items() if key not in KNOWN_BROKEN}
        fixed = KNOWN_BROKEN - set(broken)
        message = []
        if new:
            message.append(
                "These filters or orderings name a field the view's queryset does "
                "not have, so the request answers 500:\n"
                + "\n".join(
                    f"  {key}\n      {error}" for key, error in sorted(new.items())
                )
            )
        if fixed:
            message.append(
                "These now answer; remove them from KNOWN_BROKEN:\n"
                + "\n".join(f"  {key}" for key in sorted(fixed))
            )
        if message:
            self.fail("\n\n".join(message))
