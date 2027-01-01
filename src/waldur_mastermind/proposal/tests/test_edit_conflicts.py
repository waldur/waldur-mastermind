"""Two people editing one proposal: a save based on an older version of a
field is refused, and says what the field holds now."""

from unittest import mock

from rest_framework import status, test

from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, serializers
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_shared_answer_clearing import (
    ApplicationFormMixin,
    ResourceRequestFormMixin,
    SharedFormMixin,
)


class AnswerConflictMixin(SharedFormMixin):
    """On top of a form two managers of the proposal fill in."""

    def setUp(self):
        super().setUp()
        self.other = self.add_question("Methods", required=False, order=2)

    def save_from(self, user, *answers):
        """Save ``(question, value, expected_modified)`` answers."""
        self.client.force_authenticate(user)
        return self.client.post(
            self.form_url("submit_answers"),
            [
                {
                    "question_uuid": question.uuid.hex,
                    "answer_data": value,
                    "expected_modified": expected,
                }
                for question, value, expected in answers
            ],
            format="json",
        )

    def version(self, user, question):
        answer = self.read(user)[question.description]
        return answer and answer["modified"]

    def assert_conflict(self, response, question, value):
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        [conflict] = response.json()["conflicts"]
        self.assertEqual(conflict["question_uuid"], question.uuid.hex)
        answer = conflict["existing_answer"]
        self.assertEqual(answer and answer["answer_data"], value)
        return answer

    def test_an_answer_changed_since_is_not_replaced(self):
        self.saved(self.author, (self.question, "Batteries"))
        version = self.version(self.colleague, self.question)
        self.saved(self.author, (self.question, "Better batteries"))

        response = self.save_from(
            self.colleague,
            (self.question, "Solar cells", version),
            (self.other, "Simulation", None),
        )

        answer = self.assert_conflict(response, self.question, "Better batteries")
        self.assertEqual(answer["user_name"], self.author.full_name)
        self.assertNotIn("requires_review", answer)
        answers = self.read(self.author)
        self.assertEqual(answers["Objectives"]["answer_data"], "Better batteries")
        self.assertIsNone(answers["Methods"])

    def test_an_unchanged_answer_is_replaced(self):
        self.saved(self.author, (self.question, "Batteries"))
        version = self.version(self.colleague, self.question)

        response = self.save_from(
            self.colleague, (self.question, "Solar cells", version)
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_reply_gives_the_version_for_the_next_save(self):
        first = self.save_from(
            self.author, (self.question, "Batteries", None), (self.other, None, None)
        ).json()
        self.assertEqual(
            [answer["question_uuid"] for answer in first["answers"]],
            [self.question.uuid.hex, self.other.uuid.hex],
        )
        self.assertIsNone(first["answers"][1]["modified"])

        response = self.save_from(
            self.author,
            (self.question, "Better batteries", first["answers"][0]["modified"]),
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_an_answer_first_given_since_is_a_conflict(self):
        self.saved(self.author, (self.question, "Batteries"))
        response = self.save_from(self.colleague, (self.question, "Solar cells", None))
        self.assert_conflict(response, self.question, "Batteries")

    def test_an_answer_cleared_since_is_a_conflict(self):
        self.saved(self.author, (self.question, "Batteries"))
        version = self.version(self.colleague, self.question)
        self.saved(self.author, (self.question, None))

        response = self.save_from(
            self.colleague, (self.question, "Solar cells", version)
        )
        self.assert_conflict(response, self.question, None)

    def test_clearing_an_answer_changed_since_is_a_conflict(self):
        self.saved(self.author, (self.question, "Batteries"))
        version = self.version(self.colleague, self.question)
        self.saved(self.author, (self.question, "Better batteries"))

        response = self.save_from(self.colleague, (self.question, None, version))
        self.assert_conflict(response, self.question, "Better batteries")

    def test_different_questions_do_not_conflict(self):
        self.saved(self.author, (self.question, "Batteries"))
        response = self.save_from(self.colleague, (self.other, "Simulation", None))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_sending_a_save_again_is_no_conflict(self):
        for _ in range(2):
            response = self.save_from(self.author, (self.question, "Batteries", None))
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_without_a_version_the_answer_is_replaced(self):
        self.saved(self.author, (self.question, "Batteries"))
        self.saved(self.colleague, (self.question, "Solar cells"))
        answer = self.read(self.author)["Objectives"]
        self.assertEqual(answer["answer_data"], "Solar cells")

    def test_an_outsider_learns_nothing(self):
        self.saved(self.author, (self.question, "Batteries"))
        response = self.save_from(
            structure_factories.UserFactory(), (self.question, "Solar cells", None)
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertNotIn("Batteries", response.content.decode())

    def test_a_concealed_name_is_left_out(self):
        self.saved(self.author, (self.question, "Batteries"))
        with mock.patch.object(
            serializers,
            "get_concealed_applicant_attributes",
            return_value={"full_name"},
        ):
            response = self.save_from(
                self.colleague, (self.question, "Solar cells", None)
            )
        answer = self.assert_conflict(response, self.question, "Batteries")
        self.assertNotIn("user_name", answer)


class ApplicationFormConflictTest(
    ApplicationFormMixin, AnswerConflictMixin, test.APITestCase
):
    pass


class ResourceRequestConflictTest(
    ResourceRequestFormMixin, AnswerConflictMixin, test.APITestCase
):
    pass


class ProjectDetailsConflictTest(ApplicationFormMixin, test.APITestCase):
    def update(self, user, expected=None, **values):
        self.client.force_authenticate(user)
        if expected is not None:
            values["expected"] = expected
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "update_project_details"),
            values,
            format="json",
        )

    def updated(self, *args, **kwargs):
        response = self.update(*args, **kwargs)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()

    def assert_conflict(self, response, field, value, saved_by_name):
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertEqual(
            response.json()["conflicts"],
            [{"field": field, "value": value, "saved_by_name": saved_by_name}],
        )

    def test_a_field_changed_since_is_not_replaced(self):
        self.updated(self.author, name="Batteries", project_summary="Old")
        self.updated(self.author, project_summary="New")

        response = self.update(
            self.colleague,
            name="Solar cells",
            project_summary="Mine",
            expected={"name": "Batteries", "project_summary": "Old"},
        )

        self.assert_conflict(response, "project_summary", "New", self.author.full_name)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.name, "Batteries")
        self.assertEqual(self.proposal.project_summary, "New")

    def test_different_fields_do_not_conflict(self):
        self.updated(self.author, name="Batteries", project_summary="Old")
        self.updated(self.author, name="Better batteries")
        self.updated(
            self.colleague, project_summary="Mine", expected={"project_summary": "Old"}
        )
        # A title left out is kept, not asked for.
        self.assertEqual(self.proposal.name, "Better batteries")

    def test_the_saver_is_kept_per_field(self):
        self.updated(self.author, name="Batteries")
        self.updated(self.colleague, name="Batteries", project_summary="Mine")
        response = self.update(
            self.colleague, name="Solar cells", expected={"name": "Older"}
        )
        self.assert_conflict(response, "name", "Batteries", self.author.full_name)

    def test_an_unknown_saver_is_null(self):
        models.Proposal.objects.filter(pk=self.proposal.pk).update(name="Batteries")
        response = self.update(
            self.colleague, name="Solar cells", expected={"name": "Older"}
        )
        self.assert_conflict(response, "name", "Batteries", None)

    def test_a_concealed_name_is_left_out(self):
        self.updated(self.author, name="Batteries")
        with mock.patch.object(
            serializers,
            "get_concealed_applicant_attributes",
            return_value={"full_name"},
        ):
            response = self.update(
                self.colleague, name="Solar cells", expected={"name": "Older"}
            )
        self.assert_conflict(response, "name", "Batteries", None)

    def test_sending_a_save_again_is_no_conflict(self):
        before = self.proposal.name
        for _ in range(2):
            self.updated(self.author, name="Batteries", expected={"name": before})

    def test_what_a_form_does_to_a_text_is_no_edit(self):
        # As typed by the sender, sanitised when it was saved.
        self.updated(self.author, description="<b>Aims</b><script>x()</script> R&D ")
        self.updated(
            self.author,
            description="More aims",
            expected={"description": "<b>Aims</b><script>x()</script> R&D "},
        )
        # Stored before sanitising and limits, read with its line ends changed.
        stored = "<svg>Aims</svg>\r\n" + "a" * 5000
        models.Proposal.objects.filter(pk=self.proposal.pk).update(
            description=stored[:100], project_summary=stored
        )
        self.updated(
            self.author,
            description="Aims",
            project_summary="Short",
            expected={
                "description": stored[:100].replace("\r\n", "\n"),
                "project_summary": stored.replace("\r\n", "\n"),
            },
        )

    def test_science_fields_and_duration_are_compared_whole(self):
        self.fixture.call.allowed_duration_months = [6, 12]
        self.fixture.call.save()
        first, second = structure_factories.ScienceSubDomainFactory.create_batch(2)

        def fields(*shares):
            return [
                {"sub_domain": domain.uuid.hex, "share": share}
                for domain, share in zip((first, second), shares)
            ]

        self.updated(
            self.author,
            science_fields=fields(60, 40),
            requested_duration_months=6,
            expected={"science_fields": [], "requested_duration_months": None},
        )
        response = self.update(
            self.colleague,
            science_fields=fields(50, 50),
            requested_duration_months=12,
            expected={"science_fields": [], "requested_duration_months": None},
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        by_field = {row["field"]: row for row in response.json()["conflicts"]}
        self.assertEqual(
            [row["share"] for row in by_field["science_fields"]["value"]], [60, 40]
        )
        self.assertEqual(by_field["requested_duration_months"]["value"], 6)
        self.updated(
            self.colleague,
            science_fields=fields(50, 50),
            requested_duration_months=12,
            expected={
                "science_fields": fields(60, 40),
                "requested_duration_months": 6,
            },
        )

    def test_someone_who_may_only_read_learns_nothing(self):
        self.updated(self.author, name="Batteries")
        member = structure_factories.UserFactory()
        self.proposal.add_user(member, ProposalRole.MEMBER)
        for user, code in (
            (member, status.HTTP_403_FORBIDDEN),
            (structure_factories.UserFactory(), status.HTTP_404_NOT_FOUND),
        ):
            response = self.update(user, name="Mine", expected={"name": "Older"})
            self.assertEqual(response.status_code, code, response.data)
            self.assertNotIn("Batteries", response.content.decode())
