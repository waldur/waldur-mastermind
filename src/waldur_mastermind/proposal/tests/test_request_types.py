"""Values of the wrong type inside a valid request are refused (#1909)."""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import (
    CallStates,
    COITypes,
    ReviewerPoolInvitationStatuses,
)
from waldur_mastermind.proposal.tests import factories, fixtures


class AcceptPoolInvitationTest(test.APITestCase):
    def setUp(self):
        self.profile = factories.ReviewerProfileFactory(is_published=True)
        self.entry = factories.CallReviewerPoolFactory(
            reviewer=self.profile,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
            invitation_expires_at=timezone.now() + timedelta(days=1),
        )
        self.url = factories.CallReviewerPoolFactory.get_url(self.entry, "accept")
        self.client.force_authenticate(self.profile.user)

    def conflict(self):
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.entry.call)
        )
        return {
            "proposal_uuid": proposal.uuid.hex,
            "coi_type": COITypes.values[0],
        }

    def assert_status(self, expected):
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.invitation_status, expected)

    def test_wrong_type_body_leaves_the_invitation_pending(self):
        for body in (
            {"declared_conflicts": [self.conflict()]},
            {"declared_conflicts": []},
            {},
            "x",
            5,
        ):
            with self.subTest(body=body):
                response = self.client.post(self.url, body, format="json")

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assert_status(ReviewerPoolInvitationStatuses.PENDING)
                self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_wrong_type_body_of_another_user_is_not_found(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.post(self.url, {"x": 1}, format="json")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_accept_without_a_body(self):
        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_status(ReviewerPoolInvitationStatuses.ACCEPTED)

    def test_accept_with_an_empty_list(self):
        response = self.client.post(self.url, [], format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_status(ReviewerPoolInvitationStatuses.ACCEPTED)

    def test_accept_with_conflicts(self):
        response = self.client.post(self.url, [self.conflict()], format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_status(ReviewerPoolInvitationStatuses.ACCEPTED)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(reviewer=self.profile).count(), 1
        )


class AcceptPublicInvitationTest(test.APITestCase):
    def setUp(self):
        self.profile = factories.ReviewerProfileFactory(is_published=True)
        self.entry = factories.CallReviewerPoolFactory(
            reviewer=self.profile,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
            invitation_expires_at=timezone.now() + timedelta(days=1),
        )
        self.url = f"/api/reviewer-invitations/{self.entry.invitation_token}/accept/"
        self.client.force_authenticate(self.profile.user)

    def conflict(self):
        proposal = factories.ProposalFactory(
            round=factories.RoundFactory(call=self.entry.call)
        )
        return {
            "proposal_uuid": proposal.uuid.hex,
            "coi_type": COITypes.values[0],
        }

    def assert_status(self, expected):
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.invitation_status, expected)

    def test_wrong_type_declared_conflicts_leaves_the_invitation_pending(self):
        for value in (None, "", 0, False, {}, "garbage", [{"proposal_uuid": "bad"}]):
            with self.subTest(value=value):
                response = self.client.post(
                    self.url, {"declared_conflicts": value}, format="json"
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("declared_conflicts", response.data)
                self.assert_status(ReviewerPoolInvitationStatuses.PENDING)
                self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_wrong_type_from_another_user_is_forbidden(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.post(
            self.url, {"declared_conflicts": None}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_accept_without_a_body_or_with_empty_conflicts(self):
        for body in (None, {}, {"declared_conflicts": []}):
            with self.subTest(body=body):
                self.entry.invitation_status = ReviewerPoolInvitationStatuses.PENDING
                self.entry.save()

                response = (
                    self.client.post(self.url)
                    if body is None
                    else self.client.post(self.url, body, format="json")
                )

                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assert_status(ReviewerPoolInvitationStatuses.ACCEPTED)

    def test_accept_with_conflicts(self):
        response = self.client.post(
            self.url, {"declared_conflicts": [self.conflict()]}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_status(ReviewerPoolInvitationStatuses.ACCEPTED)
        self.assertEqual(
            models.ConflictOfInterest.objects.filter(reviewer=self.profile).count(), 1
        )


class DetachProposalDocumentsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.document = models.ProposalDocumentation.objects.create(
            proposal=self.proposal,
            file=SimpleUploadedFile("form.pdf", b"%PDF-1.4\n%%EOF\n"),
        )
        self.url = factories.ProposalFactory.get_url(self.proposal, "detach_documents")
        self.client.force_authenticate(self.fixture.staff)

    def is_attached(self):
        return self.proposal.proposaldocumentation_set.exists()

    def test_wrong_type_is_refused(self):
        for documents in (self.document.uuid.hex, {"a": 1}, 5, None, ["garbage"]):
            with self.subTest(documents=documents):
                response = self.client.post(
                    self.url, {"documents": documents}, format="json"
                )

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("documents", response.data)
                self.assertTrue(self.is_attached())

    def test_json_and_form_data_detach_the_document(self):
        for request_format in ("json", "multipart"):
            with self.subTest(format=request_format):
                document = models.ProposalDocumentation.objects.create(
                    proposal=self.proposal,
                    file=SimpleUploadedFile("other.pdf", b"%PDF-1.4\n%%EOF\n"),
                )
                response = self.client.post(
                    self.url,
                    {"documents": [document.uuid.hex, self.document.uuid.hex]},
                    format=request_format,
                )

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertFalse(self.is_attached())


class RepeatedRoundsTest(test.APITestCase):
    def setUp(self):
        self.call = factories.CallFactory(state=CallStates.DRAFT)
        self.url = factories.CallFactory.get_protected_url(self.call, "rounds")
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def create(self, query, **body):
        return self.client.post(
            f"{self.url}?{query}",
            {
                "start_time": "2030-01-01T10:00",
                "cutoff_time": "2030-01-03T10:00",
                **body,
            },
            format="json",
        )

    def test_wrong_type_or_range_of_count_is_refused(self):
        for count in ("abc", "0", "-1", "1.5", "61"):
            with self.subTest(count=count):
                response = self.create(f"repeat=true&count={count}")

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("count", response.data)
                self.assertFalse(self.call.round_set.exists())

    def test_wrong_type_of_a_date_is_refused(self):
        for value in ("garbage", 5, ["2030-01-01"], None):
            with self.subTest(value=value):
                response = self.create("repeat=true&count=2", start_time=value)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("start_time", response.data)
                self.assertFalse(self.call.round_set.exists())

    def test_dates_are_accepted_as_for_a_single_round(self):
        for start, cutoff in (
            ("2030-01-01T10:00", "2030-01-03T10:00"),
            ("2030-01-01T10:00:00", "2030-01-03T10:00:00"),
            ("2030-01-01T10:00:00Z", "2030-01-03T10:00:00Z"),
            ("2030-01-01T10:00:00+02:00", "2030-01-03T10:00:00+02:00"),
        ):
            with self.subTest(start=start):
                single = self.create("", start_time=start, cutoff_time=cutoff)
                self.assertEqual(single.status_code, status.HTTP_201_CREATED)
                self.call.round_set.all().delete()

                response = self.create(
                    "repeat=true&count=3", start_time=start, cutoff_time=cutoff
                )

                self.assertEqual(
                    response.status_code, status.HTTP_201_CREATED, response.data
                )
                self.assertEqual(len(response.data), 3)
                self.assertEqual(
                    response.data[0]["start_time"], single.data["start_time"]
                )
                first = single.data["start_time"]
                self.assertEqual(
                    [
                        (item.start_time, item.cutoff_time)
                        for item in self.call.round_set.order_by("start_time")
                    ],
                    [
                        (
                            first + timedelta(days=2 * i),
                            first + timedelta(days=2 * (i + 1)),
                        )
                        for i in range(3)
                    ],
                )
                self.call.round_set.all().delete()

    def test_all_rounds_are_created_or_none(self):
        # In the way of the third round only.
        existing = factories.RoundFactory(
            call=self.call,
            start_time=datetime.fromisoformat("2030-01-06T10:00:00Z"),
            cutoff_time=datetime.fromisoformat("2030-01-06T12:00:00Z"),
        )

        response = self.create("repeat=true&count=3")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(list(self.call.round_set.all()), [existing])

    def test_wrong_type_from_a_stranger_is_not_answered_with_400(self):
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.create("repeat=true&count=abc")

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_overflowing_date_range_is_refused_without_creating_rounds(self):
        response = self.create(
            "repeat=true&count=2",
            start_time="2030-01-01T00:00:00Z",
            cutoff_time="7000-01-01T00:00:00Z",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cutoff_time", response.data)
        self.assertFalse(self.call.round_set.exists())

    def test_last_round_near_max_year_does_not_overflow_computing_unused_next_round(
        self,
    ):
        response = self.create(
            "repeat=true&count=2",
            start_time="2030-01-01T00:00:00Z",
            cutoff_time="6000-01-01T00:00:00Z",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self.call.round_set.count(), 2)

    @override_settings(TIME_ZONE="Europe/Tallinn")
    def test_repeated_rounds_across_spring_dst_gap_do_not_drift(self):
        tz = ZoneInfo("Europe/Tallinn")
        timezone.activate(tz)
        self.addCleanup(timezone.deactivate)

        # 2030-03-31 03:30 does not exist in Europe/Tallinn (spring forward).
        response = self.create(
            "repeat=true&count=4",
            start_time="2030-03-29T03:30",
            cutoff_time="2030-03-30T03:30",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        rounds = list(self.call.round_set.order_by("start_time"))
        self.assertEqual(len(rounds), 4)
        # Subsequent rounds return to 03:30 instead of drifting by +1h per round.
        self.assertEqual(
            rounds[3].start_time.astimezone(tz),
            datetime(2030, 4, 1, 3, 30, tzinfo=tz),
        )
        self.assertEqual(
            rounds[3].cutoff_time,
            datetime(2030, 4, 2, 3, 30, tzinfo=tz),
        )
