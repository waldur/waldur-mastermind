"""The ``query`` filter of the proposal, call and review lists, which backs the
top-bar search: a call, a proposal or a review is found by its name or ID,
within what the user may already list, and a review by its reviewer's name
only where the user may know who wrote it."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test
from rest_framework.request import Request

from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, serializers
from waldur_mastermind.proposal.enums import CallStates, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures

# The fields the top-bar search asks for: the lists' own per-row queries
# are not the filter's.
PROPOSAL_FIELDS = ["uuid", "name", "slug"]
REVIEW_FIELDS = ["uuid", "proposal_name", "state"]


def list_sql(client, url, params):
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url, params)
    assert response.status_code == status.HTTP_200_OK, response.data
    return response, [q["sql"] for q in captured.captured_queries]


def uuids(response):
    return {row["uuid"] for row in response.data}


class ProposalQueryTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = factories.ProposalFactory(
            round=self.fixture.round,
            name="Coupled ocean climate model",
            slug="NATIONAL-R-EUROHPC-RE-201911-010",
        )
        self.other = factories.ProposalFactory(
            round=self.fixture.round,
            name="Protein folding",
            slug="NATIONAL-R-EUROHPC-RE-201911-011",
        )
        self.url = factories.ProposalFactory.get_list_url()

    def search(self, user, value):
        self.client.force_authenticate(user)
        response = self.client.get(self.url, {"query": value})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return uuids(response)

    def test_one_proposal_is_found_whatever_the_query(self):
        # Its actions read ``query`` as a search of their own (candidates).
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal), {"query": "nothing"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_matches_part_of_the_id(self):
        self.assertEqual(
            self.search(self.fixture.staff, "201911-010"), {self.proposal.uuid.hex}
        )

    def test_matches_the_id_whatever_its_case(self):
        self.assertEqual(
            self.search(self.fixture.staff, "eurohpc-re-201911-010"),
            {self.proposal.uuid.hex},
        )

    def test_matches_part_of_the_name(self):
        self.assertEqual(
            self.search(self.fixture.staff, "ocean CLIMATE"), {self.proposal.uuid.hex}
        )

    def test_blank_query_lists_everything(self):
        found = self.search(self.fixture.staff, "  ")
        self.assertTrue({self.proposal.uuid.hex, self.other.uuid.hex} <= found)

    def test_finds_nothing_the_user_cannot_list(self):
        self.assertEqual(
            self.search(structure_factories.UserFactory(), "201911-010"), set()
        )

    def test_finds_the_applicants_own_proposal(self):
        author = fixtures.author_as_manager(self.proposal)
        self.assertEqual(self.search(author, "201911"), {self.proposal.uuid.hex})

    def test_adds_no_query_and_no_distinct(self):
        self.client.force_authenticate(self.fixture.staff)
        # A round of their own, so both lists hold the same two rows.
        own_round = factories.RoundFactory(call=self.fixture.call)
        models.Proposal.objects.filter(pk__in=[self.proposal.pk, self.other.pk]).update(
            round=own_round
        )
        params = {"field": PROPOSAL_FIELDS, "round_uuid": own_round.uuid.hex}
        _, unfiltered = list_sql(self.client, self.url, params)
        response, filtered = list_sql(
            self.client, self.url, {**params, "query": "NATIONAL"}
        )
        self.assertEqual(len(response.data), 2)
        self.assertEqual(len(filtered), len(unfiltered))
        self.assertFalse(
            [
                sql
                for sql in filtered
                if "proposal_proposal" in sql and "DISTINCT" in sql
            ]
        )


class CallQueryTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = factories.CallFactory(
            manager=self.fixture.manager,
            state=CallStates.ACTIVE,
            name="EuroHPC Regular Access",
            slug="eurohpc-ra",
        )
        factories.RoundFactory(call=self.call, slug="cutoff-qx-11")
        factories.RoundFactory(call=self.call, slug="cutoff-qx-12")
        self.other = factories.CallFactory(
            manager=self.fixture.manager,
            state=CallStates.ACTIVE,
            name="Benchmark access",
            slug="benchmark",
        )

    def search(self, url, value, user=None):
        self.client.force_authenticate(user or self.fixture.staff)
        response = self.client.get(url, {"query": value})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def test_protected_list_matches_name_slug_and_round_slug(self):
        url = factories.CallFactory.get_protected_list_url()
        for value in ("regular acc", "EUROHPC-RA", "qx-11"):
            with self.subTest(value=value):
                self.assertEqual(uuids(self.search(url, value)), {self.call.uuid.hex})

    def test_public_list_matches_name_slug_and_round_slug(self):
        url = factories.CallFactory.get_public_list_url()
        user = structure_factories.UserFactory()
        for value in ("regular acc", "eurohpc-ra", "cutoff-qx"):
            with self.subTest(value=value):
                self.assertEqual(
                    uuids(self.search(url, value, user)), {self.call.uuid.hex}
                )

    def test_a_call_with_two_matching_rounds_is_listed_once(self):
        response = self.search(
            factories.CallFactory.get_protected_list_url(), "cutoff-qx"
        )
        self.assertEqual([row["uuid"] for row in response.data], [self.call.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_finds_nothing_the_user_cannot_list(self):
        response = self.search(
            factories.CallFactory.get_protected_list_url(),
            "eurohpc",
            structure_factories.UserFactory(),
        )
        self.assertEqual(uuids(response), set())

    def test_issues_no_distinct(self):
        self.client.force_authenticate(self.fixture.staff)
        _, sql = list_sql(
            self.client,
            factories.CallFactory.get_protected_list_url(),
            {"query": "cutoff"},
        )
        self.assertFalse([s for s in sql if "proposal_call" in s and "DISTINCT" in s])


class ReviewQueryBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.reviews_visible_to_submitters = True
        self.call.reviewer_identity_visible_to_submitters = False
        self.call.save()
        self.proposal = factories.ProposalFactory(
            round=self.fixture.round,
            name="Coupled ocean climate model",
            slug="NATIONAL-R-EUROHPC-RE-201911-010",
            state=ProposalStates.ACCEPTED,
        )
        self.applicant = fixtures.author_as_manager(self.proposal)
        # Not the fixture's reviewers: one of them already has a review.
        self.reviewer = structure_factories.UserFactory(
            first_name="Ada", last_name="Lovelace"
        )
        self.call.add_user(self.reviewer, CallRole.REVIEWER)
        self.review = factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=self.reviewer,
            state=models.Review.States.SUBMITTED,
        )
        self.url = factories.ReviewFactory.get_list_url()

    def search(self, user, value):
        self.client.force_authenticate(user)
        response = self.client.get(self.url, {"query": value})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return uuids(response)


class ReviewQueryTest(ReviewQueryBase):
    def test_call_manager_finds_by_proposal_name_id_and_reviewer(self):
        for value in ("ocean climate", "201911-010", "lovelace", "Ada Love"):
            with self.subTest(value=value):
                self.assertEqual(
                    self.search(self.fixture.call_manager, value),
                    {self.review.uuid.hex},
                )

    def test_reviewer_name_matches_without_accents(self):
        self.reviewer.last_name = "Lövelace"
        self.reviewer.save()
        self.assertEqual(
            self.search(self.fixture.call_manager, "Ada Lovelace"),
            {self.review.uuid.hex},
        )

    def test_applicant_finds_by_proposal(self):
        self.assertEqual(
            self.search(self.applicant, "201911-010"), {self.review.uuid.hex}
        )

    def test_applicant_cannot_find_a_hidden_reviewer_by_name(self):
        self.assertEqual(self.search(self.applicant, "Lovelace"), set())

    def test_applicant_finds_a_reviewer_the_call_shows(self):
        self.call.reviewer_identity_visible_to_submitters = True
        self.call.save()
        self.assertEqual(
            self.search(self.applicant, "Lovelace"), {self.review.uuid.hex}
        )

    def test_a_fellow_reviewer_cannot_find_another_reviewers_review(self):
        self.assertEqual(self.search(self.fixture.reviewer_2, "Lovelace"), set())
        self.assertEqual(self.search(self.fixture.reviewer_2, "201911-010"), set())

    def test_the_reviewer_finds_their_own_review(self):
        self.assertEqual(self.search(self.reviewer, "Lovelace"), {self.review.uuid.hex})

    def keep_only_the_call_managers_view_of(self, count):
        """``count`` more reviews by the same reviewer, each on a proposal of
        its own whose name matches "ocean"; the fixture's review removed."""
        self.fixture.review.delete()
        for _ in range(count):
            factories.ReviewFactory(
                proposal=factories.ProposalFactory(
                    round=self.fixture.round, name="Coupled ocean variant"
                ),
                reviewer=self.reviewer,
            )
        self.client.force_authenticate(self.fixture.call_manager)

    def test_the_filter_adds_one_query(self):
        # The reviews matched by their reviewer's name alone are read once,
        # to tell which of them the user may know the reviewer of.
        self.keep_only_the_call_managers_view_of(3)
        params = {"field": REVIEW_FIELDS}
        _, unfiltered = list_sql(self.client, self.url, params)
        response, filtered = list_sql(
            self.client, self.url, {**params, "query": "coupled ocean"}
        )
        self.assertEqual(len(response.data), 4)
        self.assertEqual(len(filtered), len(unfiltered) + 1)

    def test_reviews_matched_by_proposal_skip_the_reviewer_check(self):
        # Every review matches by its proposal and by its reviewer: none is
        # given to the per-review check of who may know the reviewer, which
        # reads each review's proposal and call.
        self.reviewer.last_name = "Ocean"
        self.reviewer.save()
        self.keep_only_the_call_managers_view_of(3)
        params = {"field": REVIEW_FIELDS}
        _, unfiltered = list_sql(self.client, self.url, params)
        response, filtered = list_sql(
            self.client, self.url, {**params, "query": "ocean"}
        )
        self.assertEqual(len(response.data), 4)
        self.assertEqual(len(filtered), len(unfiltered) + 1)


class ReviewerNameQueryCostTest(ReviewQueryBase):
    """The check of who may know a review's reviewer costs the same however
    many reviews match by the reviewer's name alone: one page of one row,
    so the list's own per-row cost stays out of the count."""

    def count_queries(self, user, value):
        self.client.force_authenticate(user)
        response, sql = list_sql(
            self.client,
            self.url,
            {"query": value, "field": ["uuid"], "page_size": 1},
        )
        return int(response["X-Result-Count"]), len(sql)

    def add_reviews_on_own_proposals(self, count, state=ProposalStates.ACCEPTED):
        for index in range(count):
            proposal = factories.ProposalFactory(
                round=self.fixture.round,
                name=f"Unrelated {index}",
                created_by=self.applicant,
                state=state,
            )
            fixtures.author_as_manager(proposal)
            factories.ReviewFactory(
                proposal=proposal,
                reviewer=self.reviewer,
                state=models.Review.States.SUBMITTED,
            )

    def test_call_team_cost_does_not_grow_with_matches(self):
        self.add_reviews_on_own_proposals(1)
        few_found, few = self.count_queries(self.fixture.call_manager, "lovelace")
        self.add_reviews_on_own_proposals(4)
        many_found, many = self.count_queries(self.fixture.call_manager, "lovelace")
        self.assertEqual((few_found, many_found), (2, 6))
        self.assertEqual(few, many)

    def test_applicant_cost_does_not_grow_with_matches(self):
        self.call.reviewer_identity_visible_to_submitters = True
        self.call.save()
        self.add_reviews_on_own_proposals(1)
        few_found, few = self.count_queries(self.applicant, "lovelace")
        self.add_reviews_on_own_proposals(4)
        many_found, many = self.count_queries(self.applicant, "lovelace")
        self.assertEqual((few_found, many_found), (2, 6))
        self.assertEqual(few, many)

    # Membership, not the whole list: the fixture's other proposals take
    # their slugs from factory sequences and the month, which any short
    # query may happen to match.
    def test_a_short_query_matches_no_reviewer_name(self):
        for value, found in (("Lo", False), ("Lov", True)):
            with self.subTest(value=value):
                listed = self.search(self.fixture.call_manager, value)
                self.assertEqual(self.review.uuid.hex in listed, found)

    def test_a_short_query_still_matches_the_proposal(self):
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            name="Coupled ocean model Qz"
        )
        listed = self.search(self.fixture.call_manager, "qz")
        self.assertIn(self.review.uuid.hex, listed)


class SearchFieldsTest(ReviewQueryBase):
    """The search asks the lists for the few fields it shows; what a user
    may not see stays hidden among them."""

    def get(self, url, user, fields, **params):
        self.client.force_authenticate(user)
        response = self.client.get(url, {"field": fields, **params})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_proposals_return_only_the_fields_asked(self):
        rows = self.get(
            factories.ProposalFactory.get_list_url(),
            self.fixture.staff,
            ["uuid", "name", "slug"],
            query="201911-010",
        )
        self.assertEqual(
            rows,
            [
                {
                    "uuid": self.proposal.uuid.hex,
                    "name": "Coupled ocean climate model",
                    "slug": "NATIONAL-R-EUROHPC-RE-201911-010",
                }
            ],
        )

    def test_a_hidden_proposal_field_is_not_added(self):
        rows = self.get(
            factories.ProposalFactory.get_list_url(),
            self.applicant,
            ["uuid"],
            query="201911-010",
        )
        self.assertEqual(rows, [{"uuid": self.proposal.uuid.hex}])

    def test_a_hidden_proposal_field_stays_hidden_when_asked(self):
        approver = structure_factories.UserFactory()
        models.Proposal.objects.filter(pk=self.proposal.pk).update(approved_by=approver)
        rows = self.get(
            factories.ProposalFactory.get_list_url(),
            self.applicant,
            ["uuid", "approved_by"],
            query="201911-010",
        )
        self.assertEqual(rows, [{"uuid": self.proposal.uuid.hex, "approved_by": None}])

    def test_reviews_return_only_the_fields_asked(self):
        rows = self.get(
            self.url,
            self.fixture.call_manager,
            ["uuid", "proposal_slug", "reviewer_full_name"],
            query="201911-010",
        )
        self.assertEqual(
            rows,
            [
                {
                    "uuid": self.review.uuid.hex,
                    "proposal_slug": "NATIONAL-R-EUROHPC-RE-201911-010",
                    "reviewer_full_name": "Ada Lovelace",
                }
            ],
        )

    def test_a_hidden_reviewer_stays_hidden_when_asked(self):
        rows = self.get(
            self.url,
            self.applicant,
            ["uuid", "reviewer_full_name", "reviewer_uuid"],
            query="201911-010",
        )
        self.assertEqual(rows, [{"uuid": self.review.uuid.hex}])


class FieldSelectionScopeTest(test.APITestCase):
    """``field`` narrows what a list or object returns when read: not a write,
    which validates every field it is sent, nor rows nested in another
    view's answer."""

    def fields(self, serializer_class, method, view_serializer=None):
        request = Request(getattr(test.APIRequestFactory(), method)("/?field=uuid"))
        view = type(
            "View", (), {"serializer_class": view_serializer or serializer_class}
        )
        context = {"request": request, "view": view()}
        return set(serializer_class(context=context).fields)

    def test_a_read_returns_the_fields_asked(self):
        for serializer_class in (
            serializers.ProposalSerializer,
            serializers.ProposalReviewSerializer,
        ):
            with self.subTest(serializer=serializer_class.__name__):
                self.assertEqual(self.fields(serializer_class, "get"), {"uuid"})

    def test_a_write_keeps_every_field(self):
        for serializer_class, needed in (
            (serializers.ProposalSerializer, "round_uuid"),
            (serializers.ProposalReviewSerializer, "reviewer"),
        ):
            for method in ("post", "patch"):
                with self.subTest(serializer=serializer_class.__name__, method=method):
                    self.assertIn(needed, self.fields(serializer_class, method))

    def test_rows_nested_in_another_answer_keep_every_field(self):
        fields = self.fields(
            serializers.ProposalReviewSerializer,
            "get",
            view_serializer=serializers.ProposalSerializer,
        )
        self.assertIn("reviewer_full_name", fields)
        self.assertIn("state", fields)
