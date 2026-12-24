"""The request serializer named in the API schema is the one that runs (#1910)."""

from unittest import mock

from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import ReviewerSuggestionStatuses
from waldur_mastermind.proposal.tests import factories


class RejectReviewerSuggestionTest(test.APITestCase):
    def setUp(self):
        self.suggestion = models.ReviewerSuggestion.objects.create(
            call=factories.CallFactory(),
            reviewer=factories.ReviewerProfileFactory(is_published=True),
            affinity_score=0.8,
        )
        self.url = f"/api/reviewer-suggestions/{self.suggestion.uuid.hex}/reject/"

    def test_declared_serializer_refuses_a_reason_that_is_not_text(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for reason in (None, {"a": 1}, ["x"], True):
            with self.subTest(reason=reason):
                response = self.client.post(self.url, {"reason": reason})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("reason", response.data)

        self.suggestion.refresh_from_db()
        self.assertEqual(self.suggestion.status, ReviewerSuggestionStatuses.PENDING)
        self.assertEqual(self.suggestion.rejection_reason, "")

    def test_declared_serializer_takes_a_reason_or_none(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        for body, expected in (
            ({"reason": "Busy"}, "Busy"),
            ({"reason": ""}, ""),
            ({}, ""),
        ):
            with self.subTest(body=body):
                self.suggestion.status = ReviewerSuggestionStatuses.PENDING
                self.suggestion.save()

                response = self.client.post(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.suggestion.refresh_from_db()
                self.assertEqual(
                    self.suggestion.status, ReviewerSuggestionStatuses.REJECTED
                )
                self.assertEqual(self.suggestion.rejection_reason, expected)

    def test_declared_serializer_does_not_come_before_the_permission(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.post(self.url, {"reason": None})

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )


@mock.patch("waldur_mastermind.proposal.views.orcid_service")
class ImportPublicationsTest(test.APITestCase):
    def setUp(self):
        self.profile = factories.ReviewerProfileFactory(is_published=True)
        self.url = factories.ReviewerProfileFactory.get_url(
            self.profile, "import-publications"
        )
        self.client.force_authenticate(self.profile.user)

    def test_declared_serializer_checks_the_source_and_the_doi(self, orcid_service):
        for body, field in (
            ({"source": "scopus"}, "source"),
            ({"source": None}, "source"),
            ({"source": ["doi"]}, "source"),
            ({"source": "doi"}, "doi"),
            ({"source": "doi", "doi": ""}, "doi"),
            ({"source": "doi", "doi": None}, "doi"),
            ({"source": "doi", "doi": ["10.1000/1"]}, "doi"),
        ):
            with self.subTest(body=body):
                response = self.client.post(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(field, response.data)
        orcid_service.import_orcid_works.assert_not_called()
        orcid_service.fetch_publication_by_doi.assert_not_called()

    def test_declared_serializer_takes_orcid_when_no_source_is_named(
        self, orcid_service
    ):
        orcid_service.import_orcid_works.return_value = {"created": 3}

        response = self.client.post(self.url, {})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"imported_count": 3})
        orcid_service.import_orcid_works.assert_called_once_with(self.profile)

    def test_declared_serializer_passes_the_doi_on(self, orcid_service):
        orcid_service.fetch_publication_by_doi.return_value = {
            "title": "A paper",
            "publication_year": 2025,
            "venue": "A journal",
        }

        response = self.client.post(self.url, {"source": "doi", "doi": "10.1000/1"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["imported_count"], 1)
        orcid_service.fetch_publication_by_doi.assert_called_once_with("10.1000/1")
        self.assertTrue(self.profile.publications.filter(doi="10.1000/1").exists())

    def test_declared_serializer_does_not_come_before_the_permission(
        self, orcid_service
    ):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.post(self.url, {"source": "scopus"})

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
