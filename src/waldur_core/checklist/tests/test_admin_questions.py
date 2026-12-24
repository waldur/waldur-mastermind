import uuid
from typing import Any, cast

from ddt import data, ddt
from rest_framework import status, test
from rest_framework.test import APIRequestFactory

from waldur_core.checklist import models, serializers
from waldur_core.checklist.tests import factories, fixtures
from waldur_core.structure.tests import fixtures as structure_fixtures

from .. import enums


@ddt
class QuestionAdminGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.url = factories.QuestionFactory.get_admin_list_url()

    @data("staff")
    def test_user_can_list_questions(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(len(response.json()))

    @data("owner")
    def test_user_cannot_list_questions(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@ddt
class QuestionAdminCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.url = factories.QuestionFactory.get_admin_list_url()
        self.checklist = factories.ChecklistFactory()

    def _get_payload(self):
        return {
            "description": "test question",
            "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
            "question_type": enums.QuestionTypes.TEXT_INPUT,
        }

    @data(
        {"operator": "not_empty", "review_answer_value": ["x"]},
        {
            "always_show_guidance": False,
            "guidance_operator": "not_empty",
            "guidance_answer_value": [],
        },
    )
    def test_not_empty_is_only_for_dependencies(self, change):
        self.client.force_authenticate(self.fixture.staff)
        payload = {**self._get_payload(), **change}
        response = self.client.post(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("only for question dependencies", str(response.data))

    @data("staff")
    def test_user_can_create_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.Question.objects.filter(description="test question").exists()
        )

    @data("owner")
    def test_user_cannot_create_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_operator_and_review_answer_value_are_required(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        payload = self._get_payload()
        payload["operator"] = enums.ConditionOperators.choices[2][0]
        payload["review_answer_value"] = ["answer"]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        payload = self._get_payload()
        payload["operator"] = enums.ConditionOperators.choices[2][0]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Both", response.json()["non_field_errors"][0])

    def test_validate_operator(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        payload = self._get_payload()
        payload["operator"] = enums.ConditionOperators.choices[3][0]
        payload["review_answer_value"] = ["answer"]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Operator", response.json()["non_field_errors"][0])

    def test_validate_review_answer_value(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        payload = self._get_payload()
        payload["operator"] = enums.ConditionOperators.choices[2][0]
        payload["review_answer_value"] = "answer"
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Review answer value", response.json()["non_field_errors"][0])


@ddt
class QuestionTriggerWithoutTypeTest(test.APITestCase):
    """A PATCH that leaves the type out is held to the saved question's."""

    def setUp(self):
        self.client.force_authenticate(fixtures.CheckListFixture().staff)

    def _patch(self, question_type, payload, **saved):
        self.question = factories.QuestionFactory(question_type=question_type, **saved)
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.question),
            payload,
            format="json",
        )
        self.question.refresh_from_db()
        return response

    @data(
        (
            enums.QuestionTypes.BOOLEAN,
            {"operator": "contains", "review_answer_value": "banana"},
            "Operator 'contains'",
        ),
        (
            enums.QuestionTypes.BOOLEAN,
            {"operator": "equals", "review_answer_value": "banana"},
            "Review answer value 'banana'",
        ),
        (
            enums.QuestionTypes.CONFIRMATION,
            {"operator": "equals", "review_answer_value": "banana"},
            "Review answer value 'banana'",
        ),
        (
            enums.QuestionTypes.BOOLEAN,
            {
                "always_show_guidance": False,
                "guidance_operator": "contains",
                "guidance_answer_value": True,
            },
            "Guidance operator 'contains'",
        ),
        (
            enums.QuestionTypes.BOOLEAN,
            {
                "always_show_guidance": False,
                "guidance_operator": "equals",
                "guidance_answer_value": "banana",
            },
            "Guidance answer value 'banana'",
        ),
    )
    def test_trigger_the_type_cannot_match_is_refused(self, case):
        question_type, payload, message = case
        response = self._patch(question_type, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(message, str(response.data))
        self.assertNotIn(
            "banana",
            (self.question.review_answer_value, self.question.guidance_answer_value),
        )

    @data(
        (
            enums.QuestionTypes.BOOLEAN,
            {"operator": "equals", "review_answer_value": True},
        ),
        (
            enums.QuestionTypes.CONFIRMATION,
            {"operator": "equals", "review_answer_value": True},
        ),
        (
            enums.QuestionTypes.NUMBER,
            {
                "always_show_guidance": False,
                "guidance_operator": "equals",
                "guidance_answer_value": 5,
            },
        ),
        (
            enums.QuestionTypes.TEXT_INPUT,
            {"operator": "contains", "review_answer_value": ["personal data"]},
        ),
    )
    def test_trigger_the_type_can_match_is_saved(self, case):
        question_type, payload = case
        response = self._patch(question_type, payload)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for name, value in payload.items():
            self.assertEqual(getattr(self.question, name), value)

    def test_guidance_value_sent_alone_is_checked_with_the_saved_operator(self):
        options = [uuid.uuid4().hex, uuid.uuid4().hex]
        response = self._patch(
            enums.QuestionTypes.SINGLE_SELECT,
            {"guidance_answer_value": options},
            always_show_guidance=False,
            guidance_operator="in",
            guidance_answer_value=options[:1],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.question.guidance_answer_value, options)

    def test_unfit_guidance_value_sent_alone_is_refused(self):
        response = self._patch(
            enums.QuestionTypes.BOOLEAN,
            {"guidance_answer_value": "banana"},
            always_show_guidance=False,
            guidance_operator="equals",
            guidance_answer_value=True,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIs(self.question.guidance_answer_value, True)

    def test_guidance_turned_to_always_shown_is_not_checked(self):
        response = self._patch(
            enums.QuestionTypes.TEXT_INPUT,
            {
                "always_show_guidance": True,
                "guidance_operator": "equals",
                "guidance_answer_value": [],
            },
            always_show_guidance=False,
            guidance_operator="contains",
            guidance_answer_value=["x"],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_other_edits_leave_an_unfit_trigger_saved_before_alone(self):
        response = self._patch(
            enums.QuestionTypes.BOOLEAN,
            {"description": "Reworded"},
            operator="contains",
            review_answer_value="banana",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


@ddt
class QuestionAdminUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.question = factories.QuestionFactory()
        self.url = factories.QuestionFactory.get_admin_url(self.question)

    def _get_payload(self):
        return {
            "description": "updated question",
        }

    @data("staff")
    def test_user_can_update_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.patch(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            models.Question.objects.filter(description="updated question").exists()
        )

    @data("owner")
    def test_user_cannot_update_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.patch(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            models.Question.objects.filter(description="updated question").exists()
        )


@ddt
class QuestionAdminDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.question = factories.QuestionFactory()
        self.url = factories.QuestionFactory.get_admin_url(self.question)

    @data("staff")
    def test_user_can_delete_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.Question.objects.filter(pk=self.question.pk).exists())

    @data("owner")
    def test_user_cannot_delete_question(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(models.Question.objects.filter(pk=self.question.pk).exists())


class QuestionAdminSerializerFieldTest(test.APITestCase):
    """Test that QuestionAdminSerializer can access all required fields."""

    def setUp(self):
        self.fixture = fixtures.CheckListFixture()

    def test_serializer_has_all_required_fields(self):
        """Test that QuestionAdminSerializer includes all expected model fields."""
        serializer = serializers.QuestionAdminSerializer()
        fields = serializer.get_fields()

        # Check that all critical fields are available
        expected_fields = [
            "uuid",
            "description",
            "required",
            "question_type",
            "order",
            "user_guidance",
            "question_options",
            "allowed_file_types",
            "allowed_mime_types",
            "max_file_size_mb",
            "max_files_count",
            "min_value",
            "max_value",
            "operator",
            "review_answer_value",
            "always_requires_review",
            "guidance_answer_value",
            "guidance_operator",
            "always_show_guidance",
            "dependency_logic_operator",
            "url",
            "checklist_name",
            "checklist_uuid",
            "checklist",
        ]

        for field_name in expected_fields:
            self.assertIn(
                field_name,
                fields,
                f"Field '{field_name}' should be available in QuestionAdminSerializer",
            )

    def test_serializer_can_serialize_question_with_file_fields(self):
        """Test that serializer can serialize a question with file-related fields."""
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf", ".doc"],
            allowed_mime_types=["application/pdf", "application/msword"],
            max_file_size_mb=10,
        )

        request = APIRequestFactory().get("/")
        request.user = self.fixture.staff
        context = {"request": request}
        serializer = serializers.QuestionAdminSerializer(question, context=context)
        data = serializer.data

        # Check that file fields are properly serialized
        self.assertEqual(data["allowed_file_types"], [".pdf", ".doc"])
        self.assertEqual(
            data["allowed_mime_types"], ["application/pdf", "application/msword"]
        )
        self.assertEqual(data["max_file_size_mb"], 10)
        self.assertEqual(data["question_type"], enums.QuestionTypes.FILE)

    def test_serializer_can_serialize_question_with_multiple_files_fields(self):
        """Test that serializer can serialize a question with multiple files fields."""
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.MULTIPLE_FILES,
            allowed_file_types=[".jpg", ".png"],
            allowed_mime_types=["image/*"],
            max_file_size_mb=5,
            max_files_count=3,
        )

        request = APIRequestFactory().get("/")
        request.user = self.fixture.staff
        context = {"request": request}
        serializer = serializers.QuestionAdminSerializer(question, context=context)
        data = serializer.data

        # Check that all fields including max_files_count are properly serialized
        self.assertEqual(data["allowed_file_types"], [".jpg", ".png"])
        self.assertEqual(data["allowed_mime_types"], ["image/*"])
        self.assertEqual(data["max_file_size_mb"], 5)
        self.assertEqual(data["max_files_count"], 3)
        self.assertEqual(data["question_type"], enums.QuestionTypes.MULTIPLE_FILES)

    def test_serializer_can_serialize_question_with_number_fields(self):
        """Test that serializer can serialize a question with number validation fields."""
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.NUMBER,
            min_value=1.0,
            max_value=100.0,
        )

        request = APIRequestFactory().get("/")
        request.user = self.fixture.staff
        context = {"request": request}
        serializer = serializers.QuestionAdminSerializer(question, context=context)
        data = serializer.data

        # Check that number validation fields are properly serialized
        self.assertEqual(float(data["min_value"]), 1.0)
        self.assertEqual(float(data["max_value"]), 100.0)
        self.assertEqual(data["question_type"], enums.QuestionTypes.NUMBER)


@ddt
class ChecklistQuestionsEndpointTest(test.APITestCase):
    """Test the checklist questions endpoint that was failing with the original error."""

    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        # Create questions with various field types that were causing the issue
        self.file_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            max_file_size_mb=10,
            description="File upload question",
        )
        self.number_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.NUMBER,
            min_value=0.0,
            max_value=100.0,
            description="Number input question",
        )
        self.multiple_files_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.MULTIPLE_FILES,
            allowed_file_types=[".jpg", ".png"],
            max_files_count=5,
            description="Multiple files question",
        )

    def _get_questions_url(self, checklist=None):
        """Get the URL for the checklist questions endpoint."""
        if checklist is None:
            checklist = self.fixture.checklist
        return factories.ChecklistFactory.get_admin_url(checklist) + "questions/"

    @data("staff")
    def test_user_can_get_checklist_questions(self, user):
        """Test that the checklist questions endpoint works without serializer errors."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Should return all questions for this checklist
        self.assertGreaterEqual(len(data), 3)  # At least our 3 created questions

        # Check that questions have the expected fields
        question_descriptions = {q["description"] for q in data}
        self.assertIn("File upload question", question_descriptions)
        self.assertIn("Number input question", question_descriptions)
        self.assertIn("Multiple files question", question_descriptions)

    @data("staff")
    def test_questions_endpoint_returns_file_fields(self, user):
        """Test that the questions endpoint properly returns file-related fields."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Find the file question in the response
        file_question_data = next(
            (q for q in data if q["description"] == "File upload question"), None
        )
        assert file_question_data is not None

        # Check that file fields are included and have correct values
        self.assertEqual(file_question_data["allowed_file_types"], [".pdf"])
        self.assertEqual(file_question_data["allowed_mime_types"], ["application/pdf"])
        self.assertEqual(file_question_data["max_file_size_mb"], 10)
        self.assertEqual(file_question_data["question_type"], enums.QuestionTypes.FILE)

    @data("staff")
    def test_questions_endpoint_returns_number_fields(self, user):
        """Test that the questions endpoint properly returns number validation fields."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Find the number question in the response
        number_question_data = next(
            (q for q in data if q["description"] == "Number input question"), None
        )
        assert number_question_data is not None

        # Check that number fields are included and have correct values
        self.assertEqual(float(number_question_data["min_value"]), 0.0)
        self.assertEqual(float(number_question_data["max_value"]), 100.0)
        self.assertEqual(
            number_question_data["question_type"], enums.QuestionTypes.NUMBER
        )

    @data("staff")
    def test_questions_endpoint_returns_multiple_files_fields(self, user):
        """Test that the questions endpoint properly returns multiple files fields."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.json()

        # Find the multiple files question in the response
        multiple_files_question_data = next(
            (q for q in data if q["description"] == "Multiple files question"), None
        )
        assert multiple_files_question_data is not None

        # Check that multiple files fields are included and have correct values
        self.assertEqual(
            multiple_files_question_data["allowed_file_types"], [".jpg", ".png"]
        )
        self.assertEqual(multiple_files_question_data["max_files_count"], 5)
        self.assertEqual(
            multiple_files_question_data["question_type"],
            enums.QuestionTypes.MULTIPLE_FILES,
        )

    @data("owner")
    def test_unauthorized_user_cannot_access_questions_endpoint(self, user):
        """Test that unauthorized users cannot access the questions endpoint."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    @data("staff")
    def test_questions_endpoint_with_pagination(self, user):
        """Test that the questions endpoint works with pagination parameters."""
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)

        url = self._get_questions_url()
        response = self.client.get(url, {"page": 1, "page_size": 10})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Should not fail with the original field error


class QuestionAdminPatchWhitelistTest(test.APITestCase):
    """Regression tests: PATCH must apply the per-type whitelists using the
    persisted question_type when the payload doesn't include question_type."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.client.force_authenticate(self.fixture.staff)
        self.checklist = factories.ChecklistFactory()
        self.text_question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
        )
        self.file_question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.FILE,
        )
        self.url = factories.QuestionFactory.get_admin_url(self.text_question)

    def test_patch_min_value_on_non_numeric_question_rejected(self):
        response = self.client.patch(self.url, {"min_value": 10}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Min and max values", str(response.data))

    def test_patch_max_value_on_non_numeric_question_rejected(self):
        response = self.client.patch(self.url, {"max_value": 100}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Min and max values", str(response.data))

    def test_patch_allowed_file_types_on_non_file_question_rejected(self):
        response = self.client.patch(
            self.url, {"allowed_file_types": [".pdf"]}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("File validation fields", str(response.data))

    def test_patch_max_file_size_mb_on_non_file_question_rejected(self):
        response = self.client.patch(self.url, {"max_file_size_mb": 10}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("File validation fields", str(response.data))

    def test_patch_max_files_count_on_file_question_rejected(self):
        # max_files_count is only valid for MULTIPLE_FILES, not FILE.
        # PATCH on an existing FILE question must still reject it.
        url = factories.QuestionFactory.get_admin_url(self.file_question)
        response = self.client.patch(url, {"max_files_count": 5}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("MULTIPLE_FILES", str(response.data))

    def test_patch_min_value_on_number_question_still_works(self):
        number_question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.NUMBER,
        )
        url = factories.QuestionFactory.get_admin_url(number_question)
        response = self.client.patch(url, {"min_value": 10}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        number_question.refresh_from_db()
        self.assertEqual(number_question.min_value, 10)


_TYPE_SETTINGS = {
    enums.QuestionTypes.NUMBER: {"min_value": 1, "max_value": 10},
    enums.QuestionTypes.YEAR: {"min_value": 2000, "max_value": 2030},
    enums.QuestionTypes.RATING: {"min_value": 1, "max_value": 5},
    enums.QuestionTypes.LIKERT: {
        "likert_scale_length": enums.LikertScaleLengths.SEVEN,
        "likert_low_label": "Bad",
        "likert_high_label": "Good",
        "likert_allow_na": True,
    },
    enums.QuestionTypes.RICH_TEXT: {
        "rich_text_char_limit": 500,
        "rich_text_toolbar_level": enums.RichTextToolbarLevels.MINIMAL,
    },
    enums.QuestionTypes.FILE: {
        "allowed_file_types": [".pdf"],
        "allowed_mime_types": ["application/pdf"],
        "max_file_size_mb": 5,
        "max_pdf_pages": 10,
    },
    enums.QuestionTypes.MULTIPLE_FILES: {
        "required": True,
        "allowed_file_types": [".pdf"],
        "max_file_size_mb": 5,
        "max_files_count": 3,
        "min_files_count": 1,
    },
    enums.QuestionTypes.MULTI_SELECT: {
        "required": True,
        "min_selections": 1,
        "max_selections": 2,
    },
    enums.QuestionTypes.REPEATING_GROUP: {"min_items": 1, "max_items": 3},
}


@ddt
class QuestionAdminTypeChangeTest(test.APITestCase):
    """A new type resets the settings of the old one that it doesn't use, so
    the form can still be exported and imported (#1592)."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.client.force_authenticate(self.fixture.staff)

    def _question(self, question_type):
        return factories.QuestionFactory(
            question_type=question_type, **_TYPE_SETTINGS[question_type]
        )

    def _patch(self, question, payload):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), payload, format="json"
        )

    @data(*_TYPE_SETTINGS)
    def test_changing_to_text_input_resets_settings(self, question_type):
        question = self._question(question_type)

        response = self._patch(
            question, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        for name in _TYPE_SETTINGS[question_type]:
            if name == "required":
                continue
            field = models.Question._meta.get_field(name)
            self.assertEqual(
                getattr(question, name), cast(Any, field).get_default(), name
            )

    def test_settings_the_new_type_uses_are_kept(self):
        question = self._question(enums.QuestionTypes.NUMBER)

        response = self._patch(question, {"question_type": enums.QuestionTypes.RATING})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.min_value, 1)
        self.assertEqual(question.max_value, 10)

    def test_multiple_files_to_file_keeps_file_settings(self):
        question = self._question(enums.QuestionTypes.MULTIPLE_FILES)

        response = self._patch(question, {"question_type": enums.QuestionTypes.FILE})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.allowed_file_types, [".pdf"])
        self.assertEqual(question.max_file_size_mb, 5)
        self.assertIsNone(question.max_files_count)
        self.assertIsNone(question.min_files_count)

    def test_same_type_keeps_settings(self):
        question = self._question(enums.QuestionTypes.NUMBER)

        response = self._patch(
            question,
            {"question_type": enums.QuestionTypes.NUMBER, "description": "Renamed"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.min_value, 1)
        self.assertEqual(question.max_value, 10)

    def test_autofill_source_is_kept_for_another_text_type(self):
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.TEXT_INPUT,
            autofill_source=enums.AutofillSources.EMAIL,
        )

        response = self._patch(question, {"question_type": enums.QuestionTypes.EMAIL})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.autofill_source, enums.AutofillSources.EMAIL)

    def test_sending_a_setting_the_new_type_does_not_use_is_refused(self):
        question = self._question(enums.QuestionTypes.NUMBER)

        response = self._patch(
            question,
            {"question_type": enums.QuestionTypes.TEXT_INPUT, "min_value": 1},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Min and max values", str(response.data))
        question.refresh_from_db()
        self.assertEqual(question.question_type, enums.QuestionTypes.NUMBER)

    def _select(self, **kwargs):
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.SINGLE_SELECT, operator="", **kwargs
        )
        option = factories.QuestionOptionFactory(question=question)
        return question, [option.uuid.hex]

    def test_review_trigger_the_new_type_cannot_match_is_cleared(self):
        question, value = self._select()
        question.operator = "in"
        question.review_answer_value = value
        question.save()

        response = self._patch(
            question, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.operator, "equals")
        self.assertEqual(question.review_answer_value, [])

    def test_guidance_trigger_the_new_type_cannot_match_is_cleared(self):
        question, value = self._select()
        question.guidance_operator = "in"
        question.guidance_answer_value = value
        question.always_show_guidance = False
        question.save()

        response = self._patch(
            question, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.guidance_operator, "equals")
        self.assertEqual(question.guidance_answer_value, [])
        self.assertTrue(question.always_show_guidance)

    def test_trigger_the_new_type_can_match_is_kept(self):
        question, value = self._select()
        question.operator = "in"
        question.review_answer_value = value
        question.save()

        response = self._patch(
            question, {"question_type": enums.QuestionTypes.MULTI_SELECT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.operator, "in")
        self.assertEqual(question.review_answer_value, value)

    def test_condition_the_new_type_cannot_match_is_refused(self):
        parent, value = self._select()
        child = factories.QuestionFactory(
            checklist=parent.checklist, description="Why?"
        )
        factories.QuestionDependencyFactory(
            question=child,
            depends_on_question=parent,
            operator="in",
            required_answer_value=value,
        )

        response = self._patch(
            parent, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Why?"', str(response.data))
        parent.refresh_from_db()
        self.assertEqual(parent.question_type, enums.QuestionTypes.SINGLE_SELECT)

    def test_any_answer_condition_allows_the_new_type(self):
        parent, _ = self._select()
        factories.QuestionDependencyFactory(
            question=factories.QuestionFactory(checklist=parent.checklist),
            depends_on_question=parent,
            operator="not_empty",
            required_answer_value=[],
        )

        response = self._patch(
            parent, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _guided_select(self):
        question, value = self._select()
        question.guidance_operator = "in"
        question.guidance_answer_value = value
        question.always_show_guidance = False
        question.save()
        return question

    def test_part_of_a_trigger_that_cannot_match_is_refused(self):
        question = self._guided_select()

        response = self._patch(
            question,
            {
                "question_type": enums.QuestionTypes.TEXT_INPUT,
                "guidance_answer_value": ["foo"],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("guidance trigger", str(response.data))
        question.refresh_from_db()
        self.assertEqual(question.question_type, enums.QuestionTypes.SINGLE_SELECT)

    def test_guidance_always_shown_is_not_checked(self):
        question = self._guided_select()

        response = self._patch(
            question,
            {
                "question_type": enums.QuestionTypes.TEXT_INPUT,
                "always_show_guidance": True,
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _yes_no(self):
        return factories.QuestionFactory(
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="equals",
            review_answer_value=True,
        )

    def test_yes_no_trigger_is_cleared_on_a_number(self):
        question = self._yes_no()

        response = self._patch(question, {"question_type": enums.QuestionTypes.NUMBER})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.review_answer_value, [])

    def test_yes_no_condition_refuses_a_number(self):
        question = self._yes_no()
        factories.QuestionDependencyFactory(
            question=factories.QuestionFactory(checklist=question.checklist),
            depends_on_question=question,
            operator="equals",
            required_answer_value=True,
        )

        response = self._patch(question, {"question_type": enums.QuestionTypes.RATING})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_guidance_with_no_value_the_new_type_cannot_use_is_cleared(self):
        question = factories.QuestionFactory(
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
            guidance_operator="equals",
            guidance_answer_value=[],
            always_show_guidance=False,
        )

        response = self._patch(
            question, {"question_type": enums.QuestionTypes.TEXT_INPUT}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertTrue(question.always_show_guidance)
