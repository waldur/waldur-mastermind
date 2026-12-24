from unittest import mock

from ddt import data, ddt
from rest_framework import status, test
from rest_framework.test import APIRequestFactory

from waldur_core.checklist import copying, enums, models, serializers, utils
from waldur_core.checklist.tests import factories
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.structure.tests import factories as structure_factories

TEXT = enums.QuestionTypes.TEXT_INPUT
GROUP = enums.QuestionTypes.REPEATING_GROUP
SECTION = enums.QuestionTypes.SECTION
NUMBER = enums.QuestionTypes.NUMBER


class AdminMixin(ApiTestCaseHost):
    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.url = factories.QuestionFactory.get_admin_list_url()

    def create(self, checklist=None, **fields):
        self.client.force_authenticate(self.staff)
        payload = {
            "description": "Question",
            "checklist": factories.ChecklistFactory.get_admin_url(
                checklist or self.checklist
            ),
            "question_type": TEXT,
            **fields,
        }
        return self.client.post(self.url, payload, format="json")

    def update(self, question, **fields):
        self.client.force_authenticate(self.staff)
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), fields, format="json"
        )


@ddt
class ExportAliasTest(AdminMixin, test.APITestCase):
    def test_alias_is_saved_and_returned(self):
        response = self.create(export_alias="pi_name")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["export_alias"], "pi_name")
        question = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(question.export_alias, "pi_name")

    def test_alias_is_unique_within_a_checklist(self):
        factories.QuestionFactory(checklist=self.checklist, export_alias="pi_name")

        response = self.create(export_alias="pi_name")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("export_alias", response.data)

    def test_same_alias_is_allowed_in_another_checklist(self):
        factories.QuestionFactory(export_alias="pi_name")

        response = self.create(export_alias="pi_name")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_question_keeps_its_own_alias_on_update(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, export_alias="pi_name"
        )

        response = self.update(question, export_alias="pi_name", required=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_questions_without_alias_do_not_clash(self):
        factories.QuestionFactory(checklist=self.checklist)

        response = self.create()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["export_alias"], "")

    @data("PI name", "pi.name", "nimi/ä")
    def test_alias_must_be_a_slug(self, alias):
        response = self.create(export_alias=alias)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("export_alias", response.data)

    def test_display_only_element_has_no_alias(self):
        response = self.create(question_type=SECTION, export_alias="details")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("export_alias", response.data)

    def test_question_of_a_repeating_group_has_no_alias(self):
        group = factories.QuestionFactory(checklist=self.checklist, question_type=GROUP)

        response = self.create(parent=group.uuid.hex, export_alias="member")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("export_alias", response.data)

    def test_question_with_alias_cannot_move_into_a_group(self):
        group = factories.QuestionFactory(checklist=self.checklist, question_type=GROUP)
        question = factories.QuestionFactory(
            checklist=self.checklist, export_alias="member"
        )

        response = self.update(question, parent=group.uuid.hex)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("export_alias", response.data)

    def test_copy_within_the_checklist_drops_the_alias(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, export_alias="pi_name"
        )

        copy = copying.copy_question(question)

        self.assertEqual(copy.export_alias, "")
        question.refresh_from_db()
        self.assertEqual(question.export_alias, "pi_name")

    def test_copy_of_a_checklist_keeps_the_alias(self):
        factories.QuestionFactory(checklist=self.checklist, export_alias="pi_name")

        copy = copying.copy_checklist(self.checklist, "Copy")

        self.assertEqual(
            list(copy.questions.values_list("export_alias", flat=True)), ["pi_name"]
        )

    def test_answer_carries_the_alias(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, export_alias="pi_name"
        )
        answer = factories.AnswerFactory(question=question)

        data = serializers.AnswerSerializer(answer).data

        self.assertEqual(data["question_export_alias"], "pi_name")


@ddt
class AutofillSourceValidationTest(AdminMixin, test.APITestCase):
    @data(
        enums.QuestionTypes.TEXT_INPUT,
        enums.QuestionTypes.TEXT_AREA,
        enums.QuestionTypes.EMAIL,
        enums.QuestionTypes.PHONE_NUMBER,
    )
    def test_source_is_allowed_on_text_types(self, question_type):
        response = self.create(question_type=question_type, autofill_source="email")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["autofill_source"], "email")

    @data(NUMBER, enums.QuestionTypes.BOOLEAN, enums.QuestionTypes.DATE)
    def test_source_is_refused_on_other_types(self, question_type):
        response = self.create(question_type=question_type, autofill_source="email")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("autofill_source", response.data)

    def test_unknown_source_is_refused(self):
        response = self.create(autofill_source="birthday")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("autofill_source", response.data)

    def test_type_change_clears_the_source(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, question_type=TEXT, autofill_source="email"
        )

        response = self.update(question, question_type=NUMBER)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.autofill_source, "")

    def test_type_change_refuses_a_source_sent_with_it(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, question_type=TEXT, autofill_source="email"
        )

        response = self.update(question, question_type=NUMBER, autofill_source="email")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("autofill_source", response.data)

    def test_question_of_a_repeating_group_has_no_source(self):
        group = factories.QuestionFactory(checklist=self.checklist, question_type=GROUP)

        response = self.create(parent=group.uuid.hex, autofill_source="email")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("autofill_source", response.data)


class AutofillValueTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(
            first_name="Ada",
            last_name="Lovelace",
            email="ada@example.com",
            organization="Analytical Engines",
        )
        self.checklist = factories.ChecklistFactory()
        self.question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=TEXT,
            autofill_source=enums.AutofillSources.ORGANIZATION,
        )
        project = structure_factories.ProjectFactory()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist, scope=project
        )

    def serialize(self, question=None, user=None, autofill=True):
        request = APIRequestFactory().get("/")
        request.user = user or self.user
        context = {"request": request, "completion": self.completion}
        if autofill:
            context["autofill_user"] = request.user
        return serializers.QuestionWithAnswerSerializer(
            question or self.question, context=context
        ).data

    def test_unanswered_question_suggests_the_profile_value(self):
        data = self.serialize()

        self.assertEqual(data["autofill_source"], "organization")
        self.assertEqual(data["autofill_value"], "Analytical Engines")

    def test_value_is_the_requesting_users(self):
        other = structure_factories.UserFactory(organization="Difference Engines")

        self.assertEqual(
            self.serialize(user=other)["autofill_value"], "Difference Engines"
        )

    def test_nothing_is_suggested_unless_the_view_names_the_answering_user(self):
        self.assertIsNone(self.serialize(autofill=False)["autofill_value"])

    def test_reviewer_serializer_suggests_nothing_without_an_answering_user(self):
        request = APIRequestFactory().get("/")
        request.user = self.user
        data = serializers.QuestionWithAnswerReviewerSerializer(
            self.question, context={"request": request, "completion": self.completion}
        ).data

        self.assertIsNone(data["autofill_value"])

    def test_answered_question_keeps_its_answer(self):
        models.Answer.objects.create(
            completion=self.completion,
            question=self.question,
            user=self.user,
            answer_data="Royal Society",
        )

        data = self.serialize()

        self.assertIsNone(data["autofill_value"])
        self.assertEqual(data["existing_answer"]["answer_data"], "Royal Society")

    def test_empty_profile_value_suggests_nothing(self):
        self.user.organization = ""
        self.user.save()

        self.assertIsNone(self.serialize()["autofill_value"])

    def test_question_without_source_suggests_nothing(self):
        question = factories.QuestionFactory(checklist=self.checklist)

        self.assertIsNone(self.serialize(question)["autofill_value"])

    def test_full_name(self):
        self.question.autofill_source = enums.AutofillSources.FULL_NAME
        self.question.save()

        self.assertEqual(self.serialize()["autofill_value"], "Ada Lovelace")

    def test_registered_resolver_is_used(self):
        self.question.autofill_source = enums.AutofillSources.ORCID
        self.question.save()

        with mock.patch.dict(
            utils.AUTOFILL_RESOLVERS,
            {enums.AutofillSources.ORCID: lambda user: "0000-0002-1825-0097"},
        ):
            self.assertEqual(self.serialize()["autofill_value"], "0000-0002-1825-0097")

    def test_source_without_resolver_suggests_nothing(self):
        self.question.autofill_source = enums.AutofillSources.ORCID
        self.question.save()

        with mock.patch.dict(utils.AUTOFILL_RESOLVERS, {}, clear=True):
            self.assertIsNone(self.serialize()["autofill_value"])
