from ddt import data, ddt
from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import fixtures as structure_fixtures

GROUP = enums.QuestionTypes.REPEATING_GROUP


class RepeatingGroupMixin:
    def make_group(self, **kwargs):
        self.checklist = factories.ChecklistFactory()
        self.group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=GROUP,
            operator="",
            order=1,
            **kwargs,
        )
        self.code = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            required=True,
            operator="",
            order=1,
        )
        self.cores = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Cores",
            question_type=enums.QuestionTypes.NUMBER,
            min_value=1,
            operator="",
            order=2,
        )
        self.kind = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            question_type=enums.QuestionTypes.SINGLE_SELECT,
            operator="",
            order=3,
        )
        self.gpu = factories.QuestionOptionFactory(question=self.kind, label="GPU")

    def row(self, code="lammps", cores=None, kind=None):
        row = {self.code.uuid.hex: code}
        if cores is not None:
            row[self.cores.uuid.hex] = cores
        if kind is not None:
            row[self.kind.uuid.hex] = kind
        return row


class RepeatingGroupAnswerTest(RepeatingGroupMixin, TestCase):
    def setUp(self):
        self.make_group(min_items=1, max_items=3)

    def test_rows_of_valid_cells_are_valid(self):
        answer = [
            self.row(cores=128, kind=[self.gpu.uuid.hex]),
            self.row(code="gromacs"),
        ]
        self.assertTrue(self.group.is_valid_answer(answer))

    def test_more_rows_than_allowed_are_refused(self):
        self.assertFalse(self.group.is_valid_answer([self.row()] * 4))
        self.assertTrue(self.group.is_valid_answer([self.row()] * 3))

    def test_rows_still_being_filled_in_can_be_saved_but_are_incomplete(self):
        unfinished = [self.row(), {self.cores.uuid.hex: 4}]
        self.assertTrue(self.group.is_valid_answer(unfinished))
        self.assertFalse(self.group.is_group_answer_complete(unfinished))
        self.assertTrue(self.group.is_group_answer_complete([self.row()]))

    def test_fewer_rows_than_the_minimum_are_incomplete(self):
        self.group.min_items = 2
        self.assertTrue(self.group.is_valid_answer([self.row()]))
        self.assertFalse(self.group.is_group_answer_complete([self.row()]))
        self.assertTrue(self.group.is_group_answer_complete([self.row()] * 2))

    def test_errors_name_the_row_and_the_question(self):
        errors = self.group.group_answer_errors([self.row(), self.row(cores=0)])
        self.assertEqual(len(errors), 1)
        self.assertIn("Row 2", str(errors[0]))
        self.assertIn("Cores", str(errors[0]))

    def test_each_cell_is_validated_by_its_question(self):
        self.assertFalse(self.group.is_valid_answer([self.row(cores=0)]))
        self.assertFalse(self.group.is_valid_answer([self.row(kind="GPU")]))

    def test_unknown_key_is_refused(self):
        foreign = factories.QuestionFactory()
        row = self.row()
        row[foreign.uuid.hex] = "x"
        self.assertFalse(self.group.is_valid_answer([row]))

    def test_rows_must_be_objects(self):
        self.assertFalse(self.group.is_valid_answer(["lammps"]))
        self.assertFalse(self.group.is_valid_answer({"a": 1}))

    def test_normalize_keys_cells_by_hex_uuid_and_drops_empty(self):
        dashed = str(self.code.uuid)
        if "-" not in dashed:
            dashed = (
                f"{dashed[:8]}-{dashed[8:12]}-{dashed[12:16]}-"
                f"{dashed[16:20]}-{dashed[20:]}"
            )
        normalized = self.group.normalize_answer(
            [{dashed: "lammps", self.cores.uuid.hex: None}, {self.code.uuid.hex: ""}]
        )
        self.assertEqual(normalized, [{self.code.uuid.hex: "lammps"}])

    def test_normalize_turns_no_rows_into_no_answer(self):
        self.assertIsNone(self.group.normalize_answer([]))
        self.assertIsNone(self.group.normalize_answer([{}]))

    def test_display_resolves_option_labels_per_row(self):
        answer = [self.row(cores=8, kind=[self.gpu.uuid.hex])]
        self.assertEqual(
            self.group.get_answer_display(answer),
            [
                {
                    self.code.uuid.hex: "lammps",
                    self.cores.uuid.hex: 8,
                    self.kind.uuid.hex: "GPU",
                }
            ],
        )

    def test_children_are_not_listed_as_questions(self):
        self.assertEqual(list(self.checklist.get_questions()), [self.group])
        self.assertEqual(list(self.checklist.get_visibility_questions()), [self.group])

    def test_required_group_counts_as_answered_once_it_has_rows(self):
        self.group.required = True
        self.group.save()
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        self.assertFalse(completion.get_completion_status()[0])
        factories.AnswerFactory(
            completion=completion, question=self.group, answer_data=[self.row()]
        )
        self.assertEqual(completion.get_completion_status(), (True, False))

    def test_required_group_with_an_unfinished_row_is_unanswered(self):
        self.group.required = True
        self.group.save()
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        factories.AnswerFactory(
            completion=completion,
            question=self.group,
            answer_data=[{self.cores.uuid.hex: 4}],
        )
        self.assertFalse(completion.get_completion_status()[0])
        self.assertEqual(completion.get_completion_percentage(), 0)


class RepeatingGroupSubmitTest(RepeatingGroupMixin, TestCase):
    def setUp(self):
        self.make_group(max_items=2)
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def validate(self, question, answer_data):
        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": question.uuid.hex, "answer_data": answer_data},
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def test_valid_rows_are_accepted_normalized(self):
        serializer, valid = self.validate(
            self.group, [self.row(cores=4), {self.code.uuid.hex: None}]
        )
        self.assertTrue(valid, serializer.errors)
        self.assertEqual(serializer.validated_data["answer_data"], [self.row(cores=4)])

    def test_empty_rows_remove_the_answer(self):
        serializer, valid = self.validate(self.group, [])
        self.assertTrue(valid, serializer.errors)
        self.assertIsNone(serializer.validated_data["answer_data"])

    def test_too_many_rows_are_refused(self):
        _, valid = self.validate(self.group, [self.row()] * 3)
        self.assertFalse(valid)

    def test_unfinished_row_is_saved(self):
        serializer, valid = self.validate(self.group, [{self.cores.uuid.hex: 4}])
        self.assertTrue(valid, serializer.errors)

    def test_invalid_cell_is_refused_by_row_and_question(self):
        serializer, valid = self.validate(self.group, [self.row(cores=0)])
        self.assertFalse(valid)
        message = str(serializer.errors)
        self.assertIn("Row 1", message)
        self.assertIn("Cores", message)

    def test_question_of_a_group_cannot_be_answered_alone(self):
        serializer, valid = self.validate(self.code, "lammps")
        self.assertFalse(valid)
        self.assertIn("repeating group", str(serializer.errors))


@ddt
class RepeatingGroupAdminTest(RepeatingGroupMixin, test.APITestCase):
    def setUp(self):
        self.make_group()
        self.client.force_authenticate(structure_fixtures.UserFixture().staff)
        self.url = factories.QuestionFactory.get_admin_list_url()

    def payload(self, **kwargs):
        payload = {
            "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
            "description": "Code name",
            "question_type": enums.QuestionTypes.TEXT_INPUT,
            "parent": self.group.uuid.hex,
        }
        payload.update(kwargs)
        return payload

    def test_question_is_added_to_a_group(self):
        response = self.client.post(self.url, self.payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(str(response.data["parent"]), self.group.uuid.hex)
        question = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(question.parent, self.group)

    def test_group_with_row_limits_is_created(self):
        response = self.client.post(
            self.url,
            self.payload(question_type=GROUP, parent=None, min_items=1, max_items=10),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["max_items"], 10)

    @data(
        enums.QuestionTypes.FILE,
        enums.QuestionTypes.MULTIPLE_FILES,
        enums.QuestionTypes.RATING,
        GROUP,
    )
    def test_type_that_cannot_go_in_a_group_is_refused(self, question_type):
        response = self.client.post(
            self.url, self.payload(question_type=question_type), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_parent_must_be_a_group(self):
        other = factories.QuestionFactory(
            checklist=self.checklist, question_type=enums.QuestionTypes.TEXT_AREA
        )
        response = self.client.post(
            self.url, self.payload(parent=other.uuid.hex), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_parent_must_be_in_the_same_checklist(self):
        other = factories.ChecklistFactory()
        response = self.client.post(
            self.url,
            self.payload(checklist=factories.ChecklistFactory.get_admin_url(other)),
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_in_a_group_cannot_trigger_review(self):
        response = self.client.post(
            self.url, self.payload(always_requires_review=True), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_row_limits_only_on_a_group(self):
        response = self.client.post(
            self.url, self.payload(parent=None, max_items=3), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_min_items_cannot_exceed_max_items(self):
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.group),
            {"min_items": 5, "max_items": 2},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_group_with_questions_keeps_its_type(self):
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.group),
            {"question_type": enums.QuestionTypes.TEXT_AREA},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_in_a_group_cannot_take_part_in_dependencies(self):
        other = factories.QuestionFactory(
            checklist=self.checklist, question_type=enums.QuestionTypes.TEXT_INPUT
        )
        response = self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(other),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    self.code
                ),
                "required_answer_value": "lammps",
                "operator": "equals",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
