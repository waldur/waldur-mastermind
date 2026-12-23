from unittest import mock

from ddt import data, ddt
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers
from waldur_core.checklist.tests import factories
from waldur_core.checklist.tests.test_integration_viewsets import (
    MockUserChecklistViewSet,
)
from waldur_core.structure.tests import factories as structure_factories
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


class TopLevelRuleMixin(RepeatingGroupMixin):
    """A group whose required "Cores" column is shown only while the
    top-level question "Runs in parallel" is answered yes."""

    def make_rule(self):
        self.make_group()
        self.parallel = factories.QuestionFactory(
            checklist=self.checklist,
            description="Runs in parallel",
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        self.cores.required = True
        self.cores.save()
        factories.QuestionDependencyFactory(
            question=self.cores,
            depends_on_question=self.parallel,
            required_answer_value=True,
            operator="equals",
        )
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def answer(self, question, answer_data):
        return factories.AnswerFactory(
            completion=self.completion, question=question, answer_data=answer_data
        )


@ddt
class TopLevelRuleAdminTest(RepeatingGroupMixin, test.APITestCase):
    def setUp(self):
        self.make_group()
        self.duration = factories.QuestionFactory(
            checklist=self.checklist,
            description="Project duration",
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
            order=0,
        )
        self.client.force_authenticate(structure_fixtures.UserFixture().staff)

    def create_rule(self, question, depends_on):
        return self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(question),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    depends_on
                ),
                "required_answer_value": 12,
                "operator": "equals",
            },
            format="json",
        )

    def other_group_question(self, checklist):
        group = factories.QuestionFactory(
            checklist=checklist, question_type=GROUP, operator=""
        )
        return factories.QuestionFactory(
            checklist=checklist,
            parent=group,
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
        )

    def test_question_of_a_group_may_depend_on_a_top_level_question(self):
        response = self.create_rule(self.cores, self.duration)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            self.cores.dependencies.get().depends_on_question, self.duration
        )

    def test_question_of_a_group_may_depend_on_one_of_the_same_group(self):
        response = self.create_rule(self.code, self.cores)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_question_of_a_group_cannot_depend_on_one_of_another_group(self):
        response = self.create_rule(
            self.code, self.other_group_question(self.checklist)
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_top_level_question_cannot_depend_on_a_question_of_a_group(self):
        response = self.create_rule(self.duration, self.cores)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_of_a_group_cannot_depend_on_another_checklist(self):
        other = factories.QuestionFactory(
            question_type=enums.QuestionTypes.NUMBER, operator=""
        )
        response = self.create_rule(self.cores, other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("own checklist", str(response.data))

    def test_question_of_a_group_cannot_depend_on_its_group(self):
        response = self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(self.cores),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    self.group
                ),
                "operator": "not_empty",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def move(self, question, **changes):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), changes, format="json"
        )

    def top_level_question(self, depends_on=None, **kwargs):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
            **kwargs,
        )
        if depends_on is not None:
            factories.QuestionDependencyFactory(
                question=question,
                depends_on_question=depends_on,
                required_answer_value=12,
                operator="equals",
            )
        return question

    def test_question_depending_on_a_top_level_question_moves_into_a_group(self):
        question = self.top_level_question(depends_on=self.duration)
        response = self.move(question, parent=self.group.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        question.refresh_from_db()
        self.assertEqual(question.parent, self.group)
        self.assertEqual(question.dependencies.count(), 1)

    def test_question_others_depend_on_stays_out_of_a_group(self):
        question = self.top_level_question()
        self.top_level_question(depends_on=question)
        response = self.move(question, parent=self.group.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_depending_on_another_checklist_stays_out_of_a_group(self):
        other = factories.QuestionFactory(
            question_type=enums.QuestionTypes.NUMBER, operator=""
        )
        question = self.top_level_question(depends_on=other)
        response = self.move(question, parent=self.group.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_depending_on_the_group_stays_out_of_it(self):
        question = self.top_level_question(depends_on=self.group)
        response = self.move(question, parent=self.group.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_a_group_depends_on_stays_in_its_checklist(self):
        factories.QuestionDependencyFactory(
            question=self.cores,
            depends_on_question=self.duration,
            required_answer_value=12,
            operator="equals",
        )
        response = self.move(
            self.duration,
            checklist=factories.ChecklistFactory.get_admin_url(
                factories.ChecklistFactory()
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@ddt
class TopLevelRuleVisibilityTest(TopLevelRuleMixin, TestCase):
    """Two rows with no cores: complete while the column is hidden, not while
    it is shown."""

    def setUp(self):
        self.make_rule()
        self.rows = [self.row(), self.row(code="gromacs")]
        self.group.required = True
        self.group.save()

    def hidden(self):
        group = models.Question.objects.get(pk=self.group.pk)
        return group.hidden_cells(self.completion.get_latest_answers())

    @data((False, True), (True, False))
    def test_required_question_is_required_only_while_shown(self, case):
        parallel, complete = case
        self.answer(self.parallel, parallel)
        group_answer = self.answer(self.group, self.rows)

        self.assertEqual(self.hidden(), set() if parallel else {self.cores.id})
        self.completion.refresh_from_db()
        self.assertEqual(self.completion.is_completed, complete)
        progress = self.completion.get_progress()
        self.assertEqual(bool(progress.unanswered_required_question_ids), not complete)
        self.assertEqual(progress.percentage, 100.0 if complete else 50.0)
        group_answer.refresh_from_db()
        self.assertEqual(group_answer.answer_data, self.rows)

    def test_unanswered_top_level_question_hides_the_question(self):
        self.answer(self.group, self.rows)
        self.assertEqual(self.hidden(), {self.cores.id})
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

    def test_question_hidden_by_a_hidden_question_is_hidden(self):
        # "Runs in parallel" is itself shown only for an HPC project.
        hpc = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
        )
        factories.QuestionDependencyFactory(
            question=self.parallel,
            depends_on_question=hpc,
            required_answer_value=True,
            operator="equals",
        )
        self.answer(hpc, False)
        self.answer(self.parallel, True)
        self.assertEqual(self.hidden(), {self.cores.id})

    def test_stored_cells_of_a_hidden_question_are_kept_and_counted_again(self):
        self.answer(self.parallel, False)
        rows = [self.row(cores=0), self.row(code="gromacs", cores=8)]
        self.answer(self.group, rows)
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

        # Shown again, the kept cells count: 0 is below the minimum.
        models.Answer.objects.filter(question=self.parallel).update(answer_data=True)
        self.assertFalse(self.completion.get_completion_status()[0])
        self.assertEqual(
            models.Answer.objects.get(question=self.group).answer_data, rows
        )


@ddt
class TopLevelRuleSubmitTest(TopLevelRuleMixin, TestCase):
    def setUp(self):
        self.make_rule()

    def submit(self, items, user=None):
        context = {"completion": self.completion}
        if user is not None:
            request = test.APIRequestFactory().post("/")
            request.user = user
            context["request"] = request
        serializer = serializers.AnswerSubmitSerializer(
            data=[
                {"question_uuid": question.uuid.hex, "answer_data": answer_data}
                for question, answer_data in items
            ],
            many=True,
            context=context,
        )
        return serializer, serializer.is_valid()

    def test_cell_of_a_hidden_question_still_has_its_type(self):
        # Hidden, a cell escapes the column's range, not its type: a number
        # column takes no structure.
        self.answer(self.parallel, False)
        serializer, is_valid = self.submit(
            [(self.group, [self.row(cores={"stored_file_id": "x"})])]
        )
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors))

    def test_no_answer_sent_leaves_another_users_answer_deciding(self):
        # Saving no answer deletes only the sender's own; the other user's
        # yes then shows the column, so its cells are checked.
        self.answer(self.parallel, True)
        sender = self.answer(self.parallel, True).user
        serializer, is_valid = self.submit(
            [(self.parallel, None), (self.group, [self.row(cores=0)])],
            user=sender,
        )
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors))

    def test_no_answer_sent_hides_when_no_one_else_answered(self):
        sender = self.answer(self.parallel, True).user
        _, is_valid = self.submit(
            [(self.parallel, None), (self.group, [self.row(cores=0)])],
            user=sender,
        )
        self.assertTrue(is_valid)

    @data((False, True), (True, False))
    def test_cell_of_a_hidden_question_is_kept_unchecked(self, case):
        parallel, valid = case
        self.answer(self.parallel, parallel)
        rows = [self.row(cores=0), self.row(code="gromacs")]
        serializer, is_valid = self.submit([(self.group, rows)])
        self.assertEqual(is_valid, valid, serializer.errors)
        if valid:
            self.assertEqual(serializer.validated_data[0]["answer_data"], rows)
        else:
            self.assertIn("Cores", str(serializer.errors))

    @data((False, True), (True, False))
    def test_answer_sent_with_the_rows_decides(self, case):
        # The stored answer says the opposite of the one sent.
        parallel, valid = case
        self.answer(self.parallel, not parallel)
        _, is_valid = self.submit(
            [(self.parallel, parallel), (self.group, [self.row(cores=0)])]
        )
        self.assertEqual(is_valid, valid)

    def stored_while_hidden(self, rows, **group_fields):
        for field, value in group_fields.items():
            setattr(self.group, field, value)
        self.group.save()
        self.answer(self.parallel, False)
        return self.answer(self.group, rows).user

    def test_showing_a_column_checks_the_rows_stored_while_it_was_hidden(self):
        self.stored_while_hidden([self.row(cores=0)])
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertFalse(is_valid)
        # The answer that shows the column carries the message.
        self.assertIn("Cores", str(serializer.errors[0]))
        self.assertIn("Row 1", str(serializer.errors[0]))

    @data(
        {"unique_columns": True},
        {"column_totals": True},
    )
    def test_showing_a_column_checks_its_rules_across_rows(self, rule):
        fields = (
            {"unique_columns": [self.cores.uuid.hex]}
            if "unique_columns" in rule
            else {"column_totals": [{"question": self.cores.uuid.hex, "max": 3}]}
        )
        self.stored_while_hidden([self.row(cores=2), self.row(cores=2)], **fields)
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors[0]))

    def test_showing_a_column_checks_its_selection_limit(self):
        tools = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Tools",
            question_type=enums.QuestionTypes.MULTI_SELECT,
            max_selections=1,
            operator="",
            order=4,
        )
        options = [
            factories.QuestionOptionFactory(question=tools, label=label)
            for label in ("MPI", "CUDA")
        ]
        factories.QuestionDependencyFactory(
            question=tools,
            depends_on_question=self.parallel,
            required_answer_value=True,
            operator="equals",
        )
        row = self.row(cores=2)
        row[tools.uuid.hex] = [option.uuid.hex for option in options]
        self.stored_while_hidden([row])
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertFalse(is_valid)
        self.assertIn("Tools", str(serializer.errors[0]))

    @data(
        [{"cores": 2}],  # corrected rows
        None,  # no rows
    )
    def test_rows_sent_with_the_answer_that_shows_the_column_stand(self, rows):
        # No rows deletes the sender's own.
        owner = self.stored_while_hidden([self.row(cores=0)])
        if rows is not None:
            rows = [self.row(**row) for row in rows]
        serializer, is_valid = self.submit(
            [(self.parallel, True), (self.group, rows)], user=owner
        )
        self.assertTrue(is_valid, serializer.errors)

    def test_clearing_rows_that_are_not_ones_own_does_not_hide_them(self):
        # No answer deletes only the sender's rows: another user's stand,
        # and are checked in the column shown.
        self.stored_while_hidden([self.row(cores=0)])
        sender = structure_factories.UserFactory()
        serializer, is_valid = self.submit(
            [(self.parallel, True), (self.group, None)], user=sender
        )
        self.assertFalse(is_valid)
        # The rows stand unchanged: the answer that shows the column is wrong.
        self.assertEqual(list(serializer.errors), [0])
        self.assertIn("Cores", str(serializer.errors[0]))

    def test_rows_of_another_user_that_come_back_are_checked(self):
        self.stored_while_hidden([self.row(cores=0)])
        self.answer(self.parallel, True)
        sender = self.answer(self.group, [self.row(cores=2)]).user
        serializer, is_valid = self.submit([(self.group, None)], user=sender)
        self.assertFalse(is_valid)
        self.assertIn("someone else", str(serializer.errors[0]))
        self.assertIn("Cores", str(serializer.errors[0]))

    def test_no_answer_that_shows_the_column_checks_the_rows(self):
        # Deleting the sender's "no" leaves another user's "yes" standing.
        self.answer(self.parallel, True)
        sender = self.answer(self.parallel, False).user
        self.answer(self.group, [self.row(cores=0)])
        serializer, is_valid = self.submit([(self.parallel, None)], user=sender)
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors[0]))

    def test_the_message_goes_on_an_answer_the_column_depends_on_through_others(
        self,
    ):
        hpc = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        factories.QuestionDependencyFactory(
            question=self.parallel,
            depends_on_question=hpc,
            required_answer_value=True,
            operator="equals",
        )
        other = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=5,
        )
        self.answer(hpc, False)
        self.answer(self.parallel, True)
        self.answer(self.group, [self.row(cores=0)])
        serializer, is_valid = self.submit([(other, "x"), (hpc, True)])
        self.assertFalse(is_valid)
        self.assertEqual(list(serializer.errors), [1])

    def test_rows_of_a_hidden_group_are_checked_when_the_group_is_shown(self):
        software = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        factories.QuestionDependencyFactory(
            question=self.group,
            depends_on_question=software,
            required_answer_value=True,
            operator="equals",
        )
        self.answer(software, False)
        self.stored_while_hidden([self.row(cores=0)])
        # Showing the column while the group is hidden shows nothing yet.
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertTrue(is_valid, serializer.errors)
        self.answer(self.parallel, True)
        serializer, is_valid = self.submit([(software, True)])
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors[0]))

    def test_errors_the_shown_column_does_not_add_are_not_reported(self):
        self.stored_while_hidden(
            [self.row(cores=2), self.row(cores=3), self.row(cores=4)]
        )
        self.group.max_items = 2
        self.group.save()
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertTrue(is_valid, serializer.errors)

    def test_too_many_rows_do_not_hide_what_the_shown_column_adds(self):
        # An admin lowered max_items after the rows were saved: the range of
        # the column shown is still checked.
        self.stored_while_hidden(
            [self.row(cores=0), self.row(cores=2), self.row(cores=3)]
        )
        self.group.max_items = 2
        self.group.save()
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors[0]))
        self.assertNotIn("At most", str(serializer.errors[0]))

    def test_a_stale_cell_does_not_hide_a_duplicate_in_a_shown_column(self):
        rows = [self.row(cores=2), self.row(code="gromacs", cores=2)]
        rows[0]["0" * 32] = "a question since deleted"
        self.stored_while_hidden(rows, unique_columns=[self.cores.uuid.hex])
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertFalse(is_valid)
        self.assertIn("same answer", str(serializer.errors[0]))

    def test_an_answer_no_question_depends_on_reads_no_groups(self):
        self.stored_while_hidden([self.row(cores=0)])
        other = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=5,
        )
        with mock.patch.object(
            models.Checklist, "get_visibility_questions"
        ) as get_visibility_questions:
            serializer, is_valid = self.submit([(other, "unrelated")])
        self.assertTrue(is_valid, serializer.errors)
        get_visibility_questions.assert_not_called()

    def test_valid_rows_stored_while_hidden_let_the_column_be_shown(self):
        self.stored_while_hidden([self.row(cores=2)])
        serializer, is_valid = self.submit([(self.parallel, True)])
        self.assertTrue(is_valid, serializer.errors)

    def test_hiding_a_column_keeps_its_cells_unchecked(self):
        self.answer(self.parallel, True)
        self.answer(self.group, [self.row(cores=0)])
        serializer, is_valid = self.submit([(self.parallel, False)])
        self.assertTrue(is_valid, serializer.errors)

    def test_an_answer_that_shows_nothing_does_not_check_the_rows(self):
        self.stored_while_hidden([self.row(cores=0)])
        other = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=5,
        )
        serializer, is_valid = self.submit([(other, "unrelated")])
        self.assertTrue(is_valid, serializer.errors)

    def test_the_message_goes_on_the_answer_the_column_depends_on(self):
        self.stored_while_hidden([self.row(cores=0)])
        other = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=5,
        )
        serializer, is_valid = self.submit([(other, "first"), (self.parallel, True)])
        self.assertFalse(is_valid)
        # Errors are keyed by the index of the answer sent.
        self.assertEqual(list(serializer.errors), [1])
        self.assertIn("Cores", str(serializer.errors[1]))

    def test_single_answer_is_judged_by_the_stored_answers(self):
        self.answer(self.parallel, False)
        serializer = serializers.AnswerSubmitSerializer(
            data={
                "question_uuid": self.group.uuid.hex,
                "answer_data": [self.row(cores=0)],
            },
            context={"completion": self.completion},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)


class TopLevelRuleServingTest(TopLevelRuleMixin, test.APITestCase):
    def setUp(self):
        self.make_rule()
        self.fixture = structure_fixtures.ProjectFixture()
        self.viewset = MockUserChecklistViewSet()
        self.project_uuid = self.fixture.project.uuid.hex
        self.viewset._test_objects[self.project_uuid] = self.fixture.project
        self.viewset._checklist_completions[self.fixture.project.uuid] = self.completion
        self.viewset.kwargs = {"uuid": self.project_uuid}

    def get_checklist(self):
        request = test.APIRequestFactory().get("/", {"include_all": "true"})
        request.user = self.fixture.staff
        with CaptureQueriesContext(connection) as queries:
            response = self.viewset.checklist(request, uuid=self.project_uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data, len(queries)

    def test_question_of_a_group_is_served_with_its_dependencies(self):
        data, _ = self.get_checklist()
        group = next(q for q in data["questions"] if q["question_type"] == GROUP)
        children = {child["description"]: child for child in group["children"]}
        self.assertEqual(
            children["Cores"]["dependencies_info"],
            {
                "logic": enums.DependencyLogicOperators.AND,
                "conditions": [
                    {
                        "question_uuid": self.parallel.uuid.hex,
                        "question_description": "Runs in parallel",
                        "operator": "equals",
                        "required_value": True,
                        "is_met": None,
                    }
                ],
            },
        )
        self.assertIsNone(children[self.code.description]["dependencies_info"])

    def add_group(self):
        group = factories.QuestionFactory(
            checklist=self.checklist, question_type=GROUP, operator=""
        )
        for _ in range(2):
            child = factories.QuestionFactory(
                checklist=self.checklist,
                parent=group,
                question_type=enums.QuestionTypes.NUMBER,
                required=True,
                operator="",
            )
            factories.QuestionDependencyFactory(
                question=child,
                depends_on_question=self.parallel,
                required_answer_value=True,
                operator="equals",
            )
        self.answer(group, [{child.uuid.hex: 1}])

    def test_query_count_does_not_grow_with_groups(self):
        self.answer(self.parallel, True)
        self.add_group()
        _, baseline = self.get_checklist()
        for _ in range(3):
            self.add_group()
        self.assertEqual(self.get_checklist()[1], baseline)


@ddt
class RepeatingGroupProgressTest(RepeatingGroupMixin, TestCase):
    """A repeating group is one question in a checklist's progress, answered
    by its rows, whether or not the questions given to ``get_progress`` hold
    the group's own questions too."""

    def setUp(self):
        self.make_group(min_items=2)
        self.other = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=2,
        )
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def progress(self, rows, required, questions):
        self.group.required = required
        self.group.save()
        if rows:
            factories.AnswerFactory(
                completion=self.completion, question=self.group, answer_data=rows
            )
        answers = self.completion.get_latest_answers()
        if questions == "all":
            questions = list(
                self.checklist.questions.prefetch_related(
                    "dependencies", "children__dependencies"
                )
            )
        return self.checklist.get_progress(answers, questions)

    @data(
        # rows, group required, group answered
        ([], True, False),
        ([{}], True, False),
        (["lammps"], True, False),  # below min_items
        (["lammps", "gromacs"], True, True),
        (["lammps", None], True, False),  # a row without its required cell
        (["lammps", "gromacs", "namd"], True, True),
        ([], False, False),
        (["lammps"], False, False),
        (["lammps", "gromacs", "namd"], False, True),
        (["lammps", None, "namd"], False, False),
    )
    def test_group_is_one_question_answered_by_its_rows(self, case):
        codes, required, answered = case
        rows = [
            self.row(code=code) if code else {self.cores.uuid.hex: 4} for code in codes
        ]
        for questions in (None, "all"):
            with self.subTest(questions=questions):
                models.Answer.objects.filter(completion=self.completion).delete()
                progress = self.progress(rows, required, questions)
                self.assertEqual(
                    progress.visible_question_ids, {self.group.id, self.other.id}
                )
                self.assertEqual(
                    progress.unanswered_required_question_ids,
                    {self.group.id} if required and not answered else set(),
                )
                self.assertEqual(progress.percentage, 50.0 if answered else 0.0)

    def test_hidden_question_of_a_group_is_not_required_in_any_row(self):
        self.cores.required = True
        self.cores.save()
        parallel = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        factories.QuestionDependencyFactory(
            question=self.cores,
            depends_on_question=parallel,
            required_answer_value=True,
            operator="equals",
        )
        factories.AnswerFactory(
            completion=self.completion, question=parallel, answer_data=False
        )
        rows = [self.row(), self.row(code="gromacs")]
        for questions in (None, "all"):
            with self.subTest(questions=questions):
                models.Answer.objects.filter(question=self.group).delete()
                progress = self.progress(rows, True, questions)
                self.assertEqual(progress.unanswered_required_question_ids, set())


class QuestionCountTest(test.APITestCase):
    """A checklist counts a repeating group as one question."""

    def setUp(self):
        self.checklist = factories.ChecklistFactory()
        factories.make_form_with_group(self.checklist)

    def test_answerable_questions(self):
        self.assertEqual(self.checklist.answerable_questions().count(), 3)

    def test_annotated_count(self):
        checklist = models.Checklist.objects.with_questions_count().get(
            pk=self.checklist.pk
        )
        self.assertEqual(checklist.questions_count, 3)

    def test_admin_count(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.get(
            factories.ChecklistFactory.get_admin_url(self.checklist)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["questions_count"], 3)
