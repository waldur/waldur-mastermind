from collections import OrderedDict
from typing import cast

from django.core.paginator import Page, Paginator
from django.db.models import QuerySet
from django.db.models.query import ModelIterable
from django.utils.functional import cached_property
from rest_framework import pagination
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param, replace_query_param

RESULT_COUNT_HEADER = "X-Result-Count"


def ordering_ends_with_unique_column(model, term) -> bool:
    """Whether an ordering term is a column that cannot repeat.

    Expressions and related lookups are treated as non-unique: their column does
    not belong to this table, so it cannot be trusted to break ties.
    """
    if not isinstance(term, str):
        return False
    name = term.lstrip("-")
    if name in ("pk", model._meta.pk.name, model._meta.pk.attname):
        return True
    try:
        field = model._meta.get_field(name)
    except Exception:
        return False
    # A nullable unique column still allows several NULLs, hence several ties.
    return field.unique and not field.null


def get_effective_ordering(queryset) -> list:
    """The ordering the database will actually apply to a queryset."""
    query = queryset.query
    if query.order_by:
        return list(query.order_by)
    if query.default_ordering:
        return list(query.get_meta().ordering or [])
    return []


def ensure_total_ordering(queryset):
    """Append the primary key unless the ordering already ends on a unique column.

    Paginated endpoints slice with LIMIT/OFFSET, and a non-unique final sort key
    is not a total order: rows sharing it are free to swap places between pages,
    so one row comes back twice and another is never seen. Model orderings carry
    their own tie-breaker, but an ordering filter replaces the ordering rather
    than extending it - ``?o=state`` leaves ``ORDER BY state`` alone - so the
    guarantee has to be re-established where the slicing happens.

    Querysets whose SELECT list is not the model's own columns are left alone:
    appending a column to ``values()`` or ``DISTINCT ON`` would change what the
    query returns rather than just its order.
    """
    if not isinstance(queryset, QuerySet):
        return queryset
    if queryset._iterable_class is not ModelIterable:
        return queryset
    query = queryset.query
    if query.distinct_fields or query.combinator or query.is_sliced:
        return queryset
    ordering = get_effective_ordering(queryset)
    if ordering and ordering_ends_with_unique_column(queryset.model, ordering[-1]):
        return queryset
    return queryset.order_by(*ordering, "pk")


class LinkHeaderPagination(pagination.PageNumberPagination):
    page_size_query_param = "page_size"
    max_page_size = 300

    def paginate_queryset(self, queryset, request, view=None):
        return super().paginate_queryset(ensure_total_ordering(queryset), request, view)

    def get_paginated_response(self, data):
        link_candidates = OrderedDict(
            (
                ("first", self.get_first_link),
                ("prev", self.get_previous_link),
                ("next", self.get_next_link),
                ("last", self.get_last_link),
            )
        )

        links = []
        for rel, get_link in link_candidates.items():
            url = get_link()
            if not url:
                continue
            attributes = "".join(
                f'; {name}="{value}"'
                for name, value in self.get_link_attributes(rel).items()
            )
            links.append(f'<{url}>; rel="{rel}"{attributes}')
        link = ", ".join(links)

        # paginate_queryset has set the page and the request.
        headers = {
            RESULT_COUNT_HEADER: str(cast(Page, self.page).paginator.count),
            "Link": link,
        }

        return Response(data, headers=headers)

    def get_link_attributes(self, rel: str) -> dict[str, str]:
        """Target attributes (RFC 8288) of the link with relation ``rel``.

        They follow ``rel``: some clients read only the parameter right after
        the URL to find ``next``, and every client ignores attributes it does
        not know.
        """
        return {}

    def get_first_link(self):
        url = cast(Request, self.request).build_absolute_uri()
        return remove_query_param(url, self.page_query_param)

    def get_last_link(self):
        url = cast(Request, self.request).build_absolute_uri()
        page_number = cast(Page, self.page).paginator.page_range[-1]
        if page_number == 1:
            return remove_query_param(url, self.page_query_param)
        return replace_query_param(url, self.page_query_param, page_number)

    def get_paginated_response_schema(self, schema):
        return schema


class CappedCountPaginator(Paginator):
    """Count at most ``count_cap`` rows.

    An exact count visits every matching row, which on a table the size of
    the event log takes longer than a request may run. Counting one row past
    the cap tells whether there are more without visiting them; the total
    then reads as the cap, and pages past it are not served.
    """

    count_cap = 10_000
    is_capped = False

    @cached_property
    def count(self):
        if not isinstance(self.object_list, QuerySet):
            return super().count
        # The order does not change the count, and dropping it lets the
        # database stop at the first rows it finds.
        found = self.object_list.order_by()[: self.count_cap + 1].count()
        self.is_capped = found > self.count_cap
        return min(found, self.count_cap)


class DeferredRowsPaginator(Paginator):
    """Pick a page by primary key, then load only its rows.

    Sorting out one page from many matches needs the sort key of every
    match. Asked for whole rows, the database reads every match in full to
    get it; asked for keys, it reads the primary key and the sort columns,
    from an index alone where one covers them, and the page's rows are
    loaded afterwards by primary key.

    Querysets that select anything but the model's own rows (annotations,
    ``values()``, ``DISTINCT ON``) are sliced as usual.
    """

    def page(self, number):
        number = self.validate_number(number)
        bottom = (number - 1) * self.per_page
        top = bottom + self.per_page
        if top + self.orphans >= self.count:
            top = self.count
        # Private Django Paginator method not declared in django-stubs.
        return self._get_page(self._rows(bottom, top), number, self)  # ty: ignore[missing-attribute]

    def _rows(self, bottom, top):
        queryset = self.object_list
        if (
            not isinstance(queryset, QuerySet)
            or getattr(queryset, "_iterable_class", None) is not ModelIterable
            or queryset.query.annotations
            or queryset.query.distinct_fields
        ):
            return queryset[bottom:top]
        pks = self._page_pks(queryset, bottom, top)
        # The base manager: the keys are already filtered, and a default
        # manager that filters again must not drop any of them.
        rows = (
            queryset.model._base_manager.using(queryset.db)
            .filter(pk__in=pks)
            .order_by()
        )
        rows.query.select_related = queryset.query.select_related
        rows.query.deferred_loading = queryset.query.deferred_loading
        rows = rows.prefetch_related(
            *getattr(queryset, "_prefetch_related_lookups", ())
        )
        by_pk = {row.pk: row for row in rows}
        return [by_pk[pk] for pk in pks if pk in by_pk]

    def _page_pks(self, queryset, bottom, top) -> list:
        return list(queryset.values_list("pk", flat=True)[bottom:top])


class LargeTablePaginator(CappedCountPaginator, DeferredRowsPaginator):
    """For lists over tables too large to count or sort in full rows.

    The matches are counted by collecting their keys, unordered, up to one
    past the cap. Under the cap that is all of them, and they are few: only
    those are then sorted for the page. Asked instead for the first matches
    in order, the database may walk the whole table along the sort index,
    checking every row in the hope of meeting them early -- on a user's feed
    among millions of events that took a minute -- and would filter the table
    a second time after counting. Past the cap the matches are many, and
    walking the sort index meets them soon.
    """

    _matched: list | None = None

    @cached_property
    def count(self):
        if not isinstance(self.object_list, QuerySet):
            return super().count
        collected = self.object_list.order_by().values_list("pk", flat=True)[
            : self.count_cap + 1
        ]
        # A filter that joins (an event filed on a scope and on its parent)
        # can name a row twice; counted once, the total matches the pages.
        # Not DISTINCT in SQL: that would have the database hash every match
        # before it could stop at the cap.
        matched = list(dict.fromkeys(collected))
        self.is_capped = len(matched) > self.count_cap
        if self.is_capped:
            return self.count_cap
        self._matched = matched
        return len(matched)

    def _page_pks(self, queryset, bottom, top) -> list:
        if self._matched is None:
            return super()._page_pks(queryset, bottom, top)
        if not self._matched:
            return []
        return list(
            queryset.model._base_manager.using(queryset.db)
            .filter(pk__in=self._matched)
            .order_by(*get_effective_ordering(queryset))
            .values_list("pk", flat=True)[bottom:top]
        )


class LargeTableLinkHeaderPagination(LinkHeaderPagination):
    """Link-header pagination for very large tables: the total is capped
    (CappedCountPaginator) and pages are picked by key (DeferredRowsPaginator).

    ``X-Result-Count`` stays a number, so clients that page by it keep
    working. When it is the cap rather than the total, the ``last`` link says
    so: ``<…>; rel="last"; capped="true"`` -- the last page served is not the
    end of the matches. ``Link`` is the header every deployment already
    exposes to a browser on another origin, so no proxy has to learn a new one.
    """

    django_paginator_class = LargeTablePaginator

    def get_link_attributes(self, rel):
        paginator = getattr(self.page, "paginator", None)
        if (
            rel == "last"
            and isinstance(paginator, CappedCountPaginator)
            and paginator.is_capped
        ):
            return {"capped": "true"}
        return {}
