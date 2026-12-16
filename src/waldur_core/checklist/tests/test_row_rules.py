from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers, utils
from waldur_core.checklist.tests import factories
from waldur_core.checklist.tests.test_repeating_group import (
    GROUP,
    RepeatingGroupMixin,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures


class RowRuleMixin(RepeatingGroupMixin):
    """A group whose required "GPU model" column is asked only in a row whose
    kind is GPU, as "Other: specify" is asked only where the type is Other."""

    def make_row_rule(self):
        self.make_group()
        self.cpu = factories.QuestionOptionFactory(question=self.kind, label="CPU")
        self.model = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="GPU model",
            question_type=enums.QuestionTypes.TEXT_INPUT,
            required=True,
            operator="",
            order=4,
        )
        self.rule(self.model, self.kind, [self.gpu.uuid.hex])
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def rule(self, question, depends_on, value, operator="in"):
        return factories.QuestionDependencyFactory(
            question=question,
            depends_on_question=depends_on,
            required_answer_value=value,
            operator=operator,
        )

    def gpu_row(self, model=None, **kwargs):
        row = self.row(kind=[self.gpu.uuid.hex], **kwargs)
        if model is not None:
            row[self.model.uuid.hex] = model
        return row

    def cpu_row(self, model=None, **kwargs):
        row = self.row(code="gromacs", kind=[self.cpu.uuid.hex], **kwargs)
        if model is not None:
            row[self.model.uuid.hex] = model
        return row

    def group_from_db(self):
        return (
            models.Question.objects.filter(pk=self.group.pk)
            .prefetch_related("children__dependencies", "children__question_options")
            .get()
        )

    def hidden(self, rows):
        hidden = self.group_from_db().hidden_cells({})
        return [set(models.hidden_in(hidden, row)) for row in rows]

    def answer(self, question, answer_data):
        return factories.AnswerFactory(
            completion=self.completion, question=question, answer_data=answer_data
        )


class RowRuleVisibilityTest(RowRuleMixin, TestCase):
    def setUp(self):
        self.make_row_rule()
        self.group.required = True
        self.group.save()

    def test_two_rows_show_the_question_differently(self):
        rows = [self.gpu_row(), self.cpu_row()]
        self.assertEqual(self.hidden(rows), [set(), {self.model.id}])

    def test_row_without_an_answer_hides_the_question(self):
        self.assertEqual(self.hidden([self.row()]), [{self.model.id}])

    def test_required_question_is_required_only_in_the_rows_that_show_it(self):
        self.answer(self.group, [self.gpu_row(model="A100"), self.cpu_row()])
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)
        self.assertEqual(self.completion.get_progress().percentage, 100.0)

    def test_required_question_shown_in_a_row_is_enforced(self):
        self.answer(self.group, [self.gpu_row(), self.cpu_row()])
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)
        self.assertEqual(
            self.completion.get_progress().unanswered_required_question_ids,
            {self.group.id},
        )

    def test_hidden_cell_kept_from_before_counts_for_nothing(self):
        # Typed in while the row was a GPU one, then the kind changed.
        rows = [self.cpu_row(model="A100")]
        self.assertEqual(self.hidden(rows), [{self.model.id}])

    def test_question_hidden_by_a_hidden_question_is_hidden(self):
        # "Count" is asked for a GPU model of "A100" only; with the model
        # hidden, its stale answer shows nothing.
        count = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
            order=5,
        )
        self.rule(count, self.model, "A100", operator="equals")
        rows = [self.gpu_row(model="A100"), self.cpu_row(model="A100")]
        self.assertEqual(self.hidden(rows), [set(), {self.model.id, count.id}])

    def test_rule_on_a_top_level_question_and_one_of_the_row(self):
        parallel = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        self.rule(self.model, parallel, True, operator="equals")
        group = self.group_from_db()
        rows = [self.gpu_row(), self.cpu_row()]
        for answer, expected in (
            (True, [set(), {self.model.id}]),
            (False, [{self.model.id}, {self.model.id}]),
        ):
            with self.subTest(answer=answer):
                self.completion.answers.all().delete()
                self.answer(parallel, answer)
                hidden = group.hidden_cells(self.completion.get_latest_answers())
                self.assertEqual(
                    [set(models.hidden_in(hidden, row)) for row in rows], expected
                )

    def test_either_rule_shows_the_question_with_or_logic(self):
        self.model.dependency_logic_operator = enums.DependencyLogicOperators.OR
        self.model.save()
        self.rule(self.model, self.code, "gromacs", operator="equals")
        rows = [self.gpu_row(), self.cpu_row(), self.row(code="namd")]
        self.assertEqual(self.hidden(rows), [set(), set(), {self.model.id}])


class RowRuleSubmitTest(RowRuleMixin, TestCase):
    def setUp(self):
        self.make_row_rule()
        # Cores are asked of a GPU row only, held to at least 1 there.
        self.rule(self.cores, self.kind, [self.gpu.uuid.hex])

    def submit(self, rows):
        serializer = serializers.AnswerSubmitSerializer(
            data=[{"question_uuid": self.group.uuid.hex, "answer_data": rows}],
            many=True,
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def test_cell_is_checked_only_in_the_rows_that_show_it(self):
        _, is_valid = self.submit([self.cpu_row(cores=0)])
        self.assertTrue(is_valid)
        serializer, is_valid = self.submit([self.gpu_row(cores=0)])
        self.assertFalse(is_valid)
        self.assertIn("Row 1", str(serializer.errors))

    def test_hidden_cell_still_has_its_type(self):
        serializer, is_valid = self.submit([self.cpu_row(cores={"x": 1})])
        self.assertFalse(is_valid)
        self.assertIn("Cores", str(serializer.errors))

    def test_cell_of_the_wrong_type_shows_nothing(self):
        # Not an option list, so not GPU: the row hides the model.
        rows = [self.row(kind="GPU")]
        self.assertEqual(self.hidden(rows), [{self.model.id, self.cores.id}])

    def test_column_total_counts_only_the_rows_that_show_the_column(self):
        self.group.column_totals = [
            {"question": self.cores.uuid.hex, "max": 8, "exact": True}
        ]
        self.group.save()
        rows = [self.gpu_row(model="A100", cores=8), self.cpu_row(cores=8)]
        _, is_valid = self.submit(rows)
        self.assertTrue(is_valid)
        group = self.group_from_db()
        hidden = group.hidden_cells({})
        self.assertTrue(group.is_group_answer_complete(rows, hidden))
        # Shown in no row, an exact total has nothing to add up to.
        self.assertTrue(group.is_group_answer_complete([self.cpu_row()], hidden))
        self.assertFalse(
            group.is_group_answer_complete(
                [self.gpu_row(model="A100", cores=4)], hidden
            )
        )

    def test_unique_column_compares_only_the_rows_that_show_it(self):
        self.group.unique_columns = [self.model.uuid.hex]
        self.group.save()
        _, is_valid = self.submit(
            [self.gpu_row(model="A100"), self.cpu_row(model="A100")]
        )
        self.assertTrue(is_valid)
        serializer, is_valid = self.submit(
            [self.gpu_row(model="A100"), self.gpu_row(model="A100")]
        )
        self.assertFalse(is_valid)
        self.assertIn("rows 1 and 2", str(serializer.errors))


class RowRuleStoredRowsTest(RowRuleMixin, TestCase):
    """A top-level answer that shows a column in more rows holds the stored
    rows to its rules in every row that shows it then."""

    def setUp(self):
        self.make_row_rule()
        self.needs = factories.QuestionFactory(
            checklist=self.checklist,
            description="Needs compute",
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        # Cores are asked of a GPU row, or of every row once compute is needed.
        self.cores.dependency_logic_operator = enums.DependencyLogicOperators.OR
        self.cores.save()
        self.rule(self.cores, self.kind, [self.gpu.uuid.hex])
        self.rule(self.cores, self.needs, True, operator="equals")
        self.answer(self.needs, False)

    def submit(self, *items):
        serializer = serializers.AnswerSubmitSerializer(
            data=[
                {"question_uuid": question.uuid.hex, "answer_data": answer_data}
                for question, answer_data in items
            ],
            many=True,
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def test_total_counts_the_rows_that_showed_the_column_already(self):
        self.group.column_totals = [
            {"question": self.cores.uuid.hex, "max": 8, "exact": False}
        ]
        self.group.save()
        # Only the GPU row shows its cores: 6 of 8.
        self.answer(
            self.group, [self.gpu_row(model="A100", cores=6), self.cpu_row(cores=5)]
        )
        serializer, is_valid = self.submit((self.needs, True))
        self.assertFalse(is_valid)
        self.assertIn("adds up to 11", str(serializer.errors))
        _, is_valid = self.submit(
            (self.needs, True),
            (self.group, [self.gpu_row(model="A100", cores=6), self.cpu_row(cores=2)]),
        )
        self.assertTrue(is_valid)

    def test_repeat_of_a_row_that_showed_the_column_already_is_refused(self):
        self.group.unique_columns = [self.cores.uuid.hex]
        self.group.save()
        self.answer(
            self.group, [self.gpu_row(model="A100", cores=4), self.cpu_row(cores=4)]
        )
        serializer, is_valid = self.submit((self.needs, True))
        self.assertFalse(is_valid)
        self.assertIn("rows 1 and 2", str(serializer.errors))

    def test_what_the_rows_shown_before_broke_is_not_reported_again(self):
        # Row 1 held 0 cores, below the minimum, while it showed them already:
        # not this change's doing. Row 2's cores, shown now, are fine.
        self.answer(
            self.group, [self.gpu_row(model="A100", cores=0), self.cpu_row(cores=5)]
        )
        _, is_valid = self.submit((self.needs, True))
        self.assertTrue(is_valid)
        # Row 2's cores, shown now, are below the minimum.
        self.answer(
            self.group, [self.gpu_row(model="A100", cores=0), self.cpu_row(cores=0)]
        )
        serializer, is_valid = self.submit((self.needs, True))
        self.assertFalse(is_valid)
        self.assertIn("Row 2", str(serializer.errors))
        self.assertNotIn("Row 1", str(serializer.errors))


class RowRuleDisplayTest(RowRuleMixin, TestCase):
    def setUp(self):
        self.make_row_rule()

    def test_hidden_cell_is_left_out_of_the_answer_shown(self):
        group = self.group_from_db()
        rows = [self.gpu_row(model="A100"), self.cpu_row(model="H100")]
        self.assertEqual(
            [
                [child.id for child, _value in row]
                for row in group.iter_group_rows(rows)
            ],
            [
                [self.code.id, self.kind.id, self.model.id],
                [self.code.id, self.kind.id],
            ],
        )
        text = group.group_answer_text(rows, lambda question, value: str(value))
        self.assertIn("A100", text)
        self.assertNotIn("H100", text)

    def make_parallel(self, runs_in_parallel):
        # "Cores" is asked only when the project runs in parallel.
        parallel = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        self.rule(self.cores, parallel, True, operator="equals")
        self.answer(parallel, runs_in_parallel)
        # Typed in while the project ran in parallel, and kept.
        self.rows = [
            self.gpu_row(model="A100", cores=64),
            self.cpu_row(model="H100", cores=32),
        ]
        self.answer(self.group, self.rows)

    def shown(self, runs_in_parallel):
        self.make_parallel(runs_in_parallel)
        group = self.group_from_db()
        hidden = group.hidden_cells(self.completion.get_latest_answers())
        return group, hidden

    def test_cell_hidden_by_a_top_level_answer_is_left_out(self):
        group, hidden = self.shown(False)
        text = group.group_answer_text(
            self.rows, lambda question, value: str(value), hidden
        )
        self.assertEqual(
            text.splitlines(),
            [
                f"{self.code.description}: lammps; "
                f"{self.kind.description}: ['{self.gpu.uuid.hex}']; GPU model: A100",
                f"{self.code.description}: gromacs; "
                f"{self.kind.description}: ['{self.cpu.uuid.hex}']",
            ],
        )
        self.assertEqual(
            [set(row) for row in group.get_answer_display(self.rows, hidden)],
            [
                {self.code.uuid.hex, self.kind.uuid.hex, self.model.uuid.hex},
                {self.code.uuid.hex, self.kind.uuid.hex},
            ],
        )

    def test_cell_shown_by_a_top_level_answer_is_kept(self):
        group, hidden = self.shown(True)
        self.assertEqual(
            [
                [child.id for child, _value in row]
                for row in group.iter_group_rows(self.rows, hidden)
            ],
            [
                [self.code.id, self.cores.id, self.kind.id, self.model.id],
                [self.code.id, self.cores.id, self.kind.id],
            ],
        )

    def test_completion_answers_leave_out_cells_hidden_by_a_top_level_answer(self):
        self.make_parallel(False)
        completion = (
            models.ChecklistCompletion.objects.filter(pk=self.completion.pk)
            .prefetch_related(
                "answers__question__question_options",
                "answers__question__children__dependencies",
            )
            .get()
        )
        answers = utils.serialize_completion_answers(completion)
        group = next(
            entry for entry in answers if entry["question_uuid"] == self.group.uuid.hex
        )
        self.assertEqual(
            [set(row) for row in group["answer"]],
            [
                {self.code.uuid.hex, self.kind.uuid.hex, self.model.uuid.hex},
                {self.code.uuid.hex, self.kind.uuid.hex},
            ],
        )

    def test_rows_are_judged_without_a_query_per_row(self):
        # The group's questions and their rules are read once, not per row.
        group = models.Question.objects.get(pk=self.group.pk)
        rows = [self.gpu_row(model="A100"), self.cpu_row(model="H100")] * 5
        with self.assertNumQueries(2):
            shown = list(group.iter_group_rows(rows))
        self.assertEqual(len(shown), 10)
        group = self.group_from_db()
        with self.assertNumQueries(0):
            hidden = group.hidden_cells({})
            [models.hidden_in(hidden, row) for row in rows]


class RowRuleAdminTest(RowRuleMixin, test.APITestCase):
    def setUp(self):
        self.make_row_rule()
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def create_rule(self, question, depends_on):
        return self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(question),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    depends_on
                ),
                "operator": "not_empty",
            },
            format="json",
        )

    def move(self, question, parent):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"parent": parent},
            format="json",
        )

    def other_group(self):
        return factories.QuestionFactory(
            checklist=self.checklist, question_type=GROUP, operator="", order=9
        )

    def test_chain_of_rules_inside_a_row_is_accepted(self):
        response = self.create_rule(self.cores, self.model)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_rule_loop_inside_a_row_is_refused(self):
        response = self.create_rule(self.kind, self.model)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_depending_on_a_question_of_the_row_stays_in_the_group(self):
        response = self.move(self.model, None)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("same repeating group", str(response.data))

    def test_question_of_the_row_others_depend_on_may_leave_the_group(self):
        # The model then depends on a top-level question, as it may.
        response = self.move(self.kind, None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_question_others_of_the_row_depend_on_stays_out_of_another_group(self):
        response = self.move(self.kind, self.other_group().uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("GPU model", str(response.data))

    def test_question_of_the_row_is_served_with_its_dependencies(self):
        info = serializers.RepeatingGroupChildSerializer(self.model).data[
            "dependencies_info"
        ]
        self.assertEqual(info["conditions"][0]["question_uuid"], self.kind.uuid.hex)
