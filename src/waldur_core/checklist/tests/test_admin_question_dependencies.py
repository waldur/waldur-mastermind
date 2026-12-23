from ddt import data, ddt
from django.core.exceptions import ValidationError
from rest_framework import status, test

from waldur_core.checklist import enums, models
from waldur_core.checklist.tests import factories, fixtures


@ddt
class QuestionDependencyAdminGetTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.url = factories.QuestionDependencyFactory.get_admin_list_url()

    @data("staff")
    def test_user_can_list_dependencies(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("owner")
    def test_user_cannot_list_dependencies(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@ddt
class QuestionDependencyAdminCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.select_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.MULTI_SELECT,
        )
        self.dependent_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.MULTI_SELECT,
        )
        self.url = factories.QuestionDependencyFactory.get_admin_list_url()

    def _get_payload(self):
        return {
            "question": factories.QuestionFactory.get_admin_url(
                self.dependent_question
            ),
            "depends_on_question": factories.QuestionFactory.get_admin_url(
                self.select_question
            ),
            "operator": "in",
            "required_answer_value": ["ce00425f1b254887a52c06093c05e207"],
        }

    @data("staff")
    def test_user_can_create_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(
            models.QuestionDependency.objects.filter(
                question=self.dependent_question,
                depends_on_question=self.select_question,
            ).exists()
        )

    @data("owner")
    def test_user_cannot_create_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.post(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_validate_operator(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        payload = self._get_payload()
        payload["operator"] = "equals"
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_validate_required_answer_value(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)
        payload = self._get_payload()
        payload["required_answer_value"] = True
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_not_empty_needs_no_value(self):
        self.client.force_authenticate(self.fixture.staff)
        payload = self._get_payload()
        payload["operator"] = "not_empty"
        del payload["required_answer_value"]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["required_answer_value"], [])

    def test_not_empty_drops_a_given_value(self):
        self.client.force_authenticate(self.fixture.staff)
        payload = self._get_payload()
        payload["operator"] = "not_empty"
        payload["required_answer_value"] = "anything"
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["required_answer_value"], [])

    def test_value_is_required_unless_not_empty(self):
        # A boolean condition takes None as a value, but the column does not.
        self.client.force_authenticate(self.fixture.staff)
        parent = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
        )
        payload = self._get_payload()
        payload["depends_on_question"] = factories.QuestionFactory.get_admin_url(parent)
        payload["operator"] = "equals"
        del payload["required_answer_value"]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(
        *[
            choice[0]
            for choice in enums.QuestionTypes.CHOICES
            if choice[0] not in enums.QuestionTypes.DISPLAY_ONLY_TYPES
            and choice[0] != enums.QuestionTypes.CONFIRMATION
        ]
    )
    def test_not_empty_is_valid_for_every_answerable_question_type(self, question_type):
        self.client.force_authenticate(self.fixture.staff)
        parent = factories.QuestionFactory(
            checklist=self.fixture.checklist, question_type=question_type
        )
        payload = self._get_payload()
        payload["depends_on_question"] = factories.QuestionFactory.get_admin_url(parent)
        payload["operator"] = "not_empty"
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @data(("equals", True, True), ("equals", False, False), ("not_empty", [], False))
    def test_a_condition_on_a_confirmation_asks_whether_it_is_ticked(self, case):
        operator, value, accepted = case
        self.client.force_authenticate(self.fixture.staff)
        parent = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.CONFIRMATION,
        )
        payload = self._get_payload()
        payload["depends_on_question"] = factories.QuestionFactory.get_admin_url(parent)
        payload["operator"] = operator
        payload["required_answer_value"] = value
        response = self.client.post(self.url, payload)
        self.assertEqual(
            response.status_code,
            status.HTTP_201_CREATED if accepted else status.HTTP_400_BAD_REQUEST,
            response.data,
        )

    def test_date_question_dependency_with_string_date(self):
        """Test that date question dependencies work with string date values"""
        user = self.fixture.staff
        self.client.force_authenticate(user)

        # Create a date question
        date_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.DATE,
            description="Set a Date?",
        )

        # Create a dependent question
        dependent_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
        )

        payload = {
            "question": factories.QuestionFactory.get_admin_url(dependent_question),
            "depends_on_question": factories.QuestionFactory.get_admin_url(
                date_question
            ),
            "operator": "equals",
            "required_answer_value": "2025-09-05",  # String date format
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(
            response.status_code,
            status.HTTP_201_CREATED,
            f"Expected 201, got {response.status_code}: {response.data}",
        )

        # Verify the dependency was created
        dependency = models.QuestionDependency.objects.get(uuid=response.data["uuid"])
        self.assertEqual(dependency.required_answer_value, "2025-09-05")
        self.assertEqual(dependency.operator, "equals")

    def test_validate_circular(self):
        user = self.fixture.staff
        self.client.force_authenticate(user)

        # Test direct self-dependency (question depends on itself)
        payload = self._get_payload()
        payload["question"] = payload["depends_on_question"]
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Test circular dependency through another question
        # Create a third question
        third_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.MULTI_SELECT,
        )

        # First, create dependency: dependent_question depends on select_question
        payload = self._get_payload()
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Now try to create circular dependency: select_question depends on third_question,
        # but third_question would depend on dependent_question, creating a cycle
        payload["question"] = factories.QuestionFactory.get_admin_url(
            self.select_question
        )
        payload["depends_on_question"] = factories.QuestionFactory.get_admin_url(
            third_question
        )
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Now try to create the dependency that would complete the cycle:
        # third_question depends on dependent_question
        payload["question"] = factories.QuestionFactory.get_admin_url(third_question)
        payload["depends_on_question"] = factories.QuestionFactory.get_admin_url(
            self.dependent_question
        )
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@ddt
class SingleSelectSeveralOptionsConditionTest(test.APITestCase):
    """An answer to a single-select question is one option, but an 'is one
    of' condition on it names the options to match, so it may name several."""

    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.single_select = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.SINGLE_SELECT,
        )
        self.options = factories.QuestionOptionFactory.create_batch(
            3, question=self.single_select
        )
        self.dependent_question = factories.QuestionFactory(
            checklist=self.fixture.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
        )
        self.url = factories.QuestionDependencyFactory.get_admin_list_url()
        self.client.force_authenticate(self.fixture.staff)

    def _payload(self, operator, value):
        return {
            "question": factories.QuestionFactory.get_admin_url(
                self.dependent_question
            ),
            "depends_on_question": factories.QuestionFactory.get_admin_url(
                self.single_select
            ),
            "operator": operator,
            "required_answer_value": value,
        }

    def _option_uuids(self, count):
        return [option.uuid.hex for option in self.options[:count]]

    @data("in", "not_in")
    def test_create_with_several_options(self, operator):
        value = self._option_uuids(3)
        response = self.client.post(
            self.url, self._payload(operator, value), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        dependency = models.QuestionDependency.objects.get(uuid=response.data["uuid"])
        self.assertEqual(dependency.operator, operator)
        self.assertEqual(dependency.required_answer_value, value)

    @data("in", "not_in")
    def test_update_to_several_options(self, operator):
        response = self.client.post(
            self.url, self._payload(operator, self._option_uuids(1)), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        value = self._option_uuids(2)
        response = self.client.put(
            response.data["url"], self._payload(operator, value), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["required_answer_value"], value)

    @data("in", "not_in")
    def test_empty_list_is_refused(self, operator):
        response = self.client.post(
            self.url, self._payload(operator, []), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_answer_with_several_options_is_refused(self):
        self.assertTrue(self.single_select.is_valid_answer(self._option_uuids(1)))
        self.assertFalse(self.single_select.is_valid_answer(self._option_uuids(2)))

    @data("in", "not_in")
    def test_patch_value_only_keeps_stored_operator(self, operator):
        response = self.client.post(
            self.url, self._payload(operator, self._option_uuids(1)), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        value = self._option_uuids(3)
        response = self.client.patch(
            response.data["url"], {"required_answer_value": value}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["operator"], operator)
        self.assertEqual(response.data["required_answer_value"], value)

    def test_patch_operator_only_is_checked_against_stored_value(self):
        response = self.client.post(
            self.url, self._payload("in", self._option_uuids(1)), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        url = response.data["url"]
        response = self.client.patch(url, {"operator": "not_in"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["required_answer_value"], self._option_uuids(1))
        # 'equals' is not an operator a single-select question takes.
        response = self.client.patch(url, {"operator": "equals"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_empty_value_is_refused(self):
        response = self.client.post(
            self.url, self._payload("in", self._option_uuids(2)), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.client.patch(
            response.data["url"], {"required_answer_value": []}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@ddt
class QuestionDependencyAdminUpdateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.question_dependency = self.fixture.question_dependency
        self.url = factories.QuestionDependencyFactory.get_admin_url(
            self.question_dependency
        )

    def _get_payload(self):
        return {
            "question": factories.QuestionFactory.get_admin_url(
                self.question_dependency.question
            ),
            "depends_on_question": factories.QuestionFactory.get_admin_url(
                self.question_dependency.depends_on_question
            ),
            "operator": self.question_dependency.operator,
            "required_answer_value": ["second"],
        }

    @data("staff")
    def test_user_can_update_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.put(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            models.QuestionDependency.objects.filter(
                pk=self.question_dependency.pk,
                required_answer_value=["second"],
            ).exists()
        )

    @data("owner")
    def test_user_cannot_update_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.put(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(
            models.QuestionDependency.objects.filter(
                pk=self.question_dependency.pk,
                required_answer_value=["second"],
            ).exists()
        )


@ddt
class QuestionDependencyAdminDeleteTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.question_dependency = self.fixture.question_dependency
        self.url = factories.QuestionDependencyFactory.get_admin_url(
            self.question_dependency
        )

    @data("staff")
    def test_user_can_delete_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.QuestionDependency.objects.filter(
                pk=self.question_dependency.pk
            ).exists()
        )

    @data("owner")
    def test_user_cannot_delete_dependency(self, user):
        user = getattr(self.fixture, user)
        self.client.force_authenticate(user)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.QuestionDependency.objects.filter(
                pk=self.question_dependency.pk
            ).exists()
        )


class QuestionVisibilityTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.CheckListFixture()
        self.user = self.fixture.user

    def test_question_visibility_with_dependencies(self):
        # Create completion for visibility testing
        from waldur_core.checklist.models import ChecklistCompletion
        from waldur_core.structure.tests.fixtures import ProjectFixture

        project_fixture = ProjectFixture()
        completion = ChecklistCompletion.objects.create(
            checklist=self.fixture.checklist,
            scope=project_fixture.project,
        )

        self.assertEqual(
            len(self.fixture.checklist.get_visible_questions(completion)), 1
        )
        factories.AnswerFactory(
            question=self.fixture.question,
            user=self.user,
            completion=completion,
            answer_data="my first answer",
        )
        self.assertEqual(
            len(self.fixture.checklist.get_visible_questions(completion)), 2
        )


@ddt
class QuestionDependencyCleanTest(test.APITestCase):
    """Django admin and the call import validate the model, not the serializer."""

    def setUp(self):
        fixture = fixtures.CheckListFixture()
        self.dependency = models.QuestionDependency(
            question=factories.QuestionFactory(checklist=fixture.checklist),
            depends_on_question=factories.QuestionFactory(
                checklist=fixture.checklist,
                question_type=enums.QuestionTypes.BOOLEAN,
            ),
            operator="equals",
        )

    @data(None, "", [], {})
    def test_value_is_required(self, value):
        self.dependency.required_answer_value = value
        with self.assertRaises(ValidationError) as e:
            self.dependency.full_clean()
        self.assertIn("required_answer_value", e.exception.message_dict)

    def test_false_is_a_value(self):
        self.dependency.required_answer_value = False
        self.dependency.full_clean()

    def test_not_empty_needs_no_value(self):
        self.dependency.operator = "not_empty"
        self.dependency.required_answer_value = None
        self.dependency.full_clean()
        self.assertEqual(self.dependency.required_answer_value, [])
