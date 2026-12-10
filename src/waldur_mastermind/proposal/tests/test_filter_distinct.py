import inspect

import django_filters
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import filters, models
from waldur_mastermind.proposal.enums import CallStates, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures


def crosses_to_many(model, field_name):
    """Whether the lookup path ``field_name`` follows a reverse FK or a
    many-to-many relation, the only joins that can repeat a row; None when
    the path cannot be read from the models (an annotation, a generic FK)."""
    for part in field_name.split("__"):
        field = next(
            (f for f in model._meta.get_fields() if f.name == part),
            None,
        )
        if field is None:
            return None
        if not field.is_relation:
            return False
        if field.one_to_many or field.many_to_many:
            return True
        model = field.related_model
        if model is None:
            return None
    return False


def field_filters():
    """(name, filter, crosses to-many) for every filter of a model field in
    proposal/filters.py. A method filter builds its own queryset, and
    django-filter applies no distinct to it."""
    for _, filterset in inspect.getmembers(filters, inspect.isclass):
        if not issubclass(filterset, django_filters.FilterSet):
            continue
        model = filterset._meta.model
        if model is None:
            continue
        for name, flt in filterset.base_filters.items():
            if flt.method is not None or isinstance(flt, django_filters.OrderingFilter):
                continue
            yield (
                f"{filterset.__name__}.{name}",
                flt,
                crosses_to_many(model, flt.field_name),
            )


class FilterDistinctTest(SimpleTestCase):
    """A filter de-duplicates exactly when its lookup can repeat a row.

    A MultipleChoiceFilter wraps the whole list query in SELECT DISTINCT
    unless told otherwise; on a lookup that joins no to-many relation that
    removes nothing, and on the proposal list it cost seconds per request
    (waldur/waldur-mastermind#1570). The other way round, a lookup through a
    to-many relation without it lists a row once per match."""

    def test_filters_on_single_valued_lookups_skip_distinct(self):
        self.assertEqual(
            [
                name
                for name, flt, to_many in field_filters()
                if isinstance(flt, django_filters.MultipleChoiceFilter)
                and flt.distinct
                and to_many is False
            ],
            [],
        )

    def test_filters_through_to_many_lookups_deduplicate(self):
        self.assertEqual(
            [
                name
                for name, flt, to_many in field_filters()
                if to_many and not flt.distinct
            ],
            [],
        )


class CallProviderFilterTest(test.APITestCase):
    """A call with two offerings of one provider is listed once on that
    provider's Calls tab, with a state filter and without."""

    def setUp(self):
        self.call = factories.CallFactory(state=CallStates.ACTIVE)
        first = factories.RequestedOfferingFactory(call=self.call)
        self.provider = first.offering.customer
        factories.RequestedOfferingFactory(
            call=self.call,
            offering=marketplace_factories.OfferingFactory(customer=self.provider),
        )
        self.client.force_authenticate(structure_factories.UserFactory())

    def list_calls(self, **params):
        response = self.client.get(
            factories.CallFactory.get_public_list_url(),
            {"offerings_provider_uuid": self.provider.uuid.hex, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_listed_once_with_a_state_filter(self):
        response = self.list_calls(state=[CallStates.ACTIVE])
        self.assertEqual([c["uuid"] for c in response.data], [self.call.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_listed_once_without_one(self):
        response = self.list_calls()
        self.assertEqual([c["uuid"] for c in response.data], [self.call.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")


class ProposalStateFilterQueryTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save(update_fields=["state"])
        self.url = factories.ProposalFactory.get_list_url()
        self.client.force_authenticate(self.fixture.staff)

    def list_sql(self, params):
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        sql = [
            q["sql"]
            for q in captured.captured_queries
            if "proposal_proposal" in q["sql"]
        ]
        return response, sql

    def assert_lists(self, response, states):
        expected = {
            p.uuid.hex for p in models.Proposal.objects.filter(state__in=states)
        }
        self.assertEqual({p["uuid"] for p in response.data}, expected)
        self.assertEqual(response["X-Result-Count"], str(len(expected)))

    def test_state_filter_issues_no_distinct(self):
        # The default filter of My proposals.
        states = [
            ProposalStates.DRAFT,
            ProposalStates.SUBMITTED,
            ProposalStates.IN_REVIEW,
            ProposalStates.ACCEPTED,
        ]
        response, sql = self.list_sql({"state": states})
        self.assertTrue(sql)
        self.assertFalse([q for q in sql if "DISTINCT" in q.upper()])
        self.assert_lists(response, states)
        self.assertIn(self.proposal.uuid.hex, {p["uuid"] for p in response.data})

    def test_state_filter_still_excludes_other_states(self):
        response, _ = self.list_sql({"state": [ProposalStates.ACCEPTED]})
        self.assert_lists(response, [ProposalStates.ACCEPTED])
        self.assertNotIn(self.proposal.uuid.hex, {p["uuid"] for p in response.data})
