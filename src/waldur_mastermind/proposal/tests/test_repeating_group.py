"""A repeating group in the forms of a call: the applicant's form and the
forms of its workflow steps."""

import types
from typing import Any, cast

from ddt import data, ddt
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import ApiTestCaseHost, present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_mastermind.proposal import dry_run, panel_exports, serializers
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.fixtures import ensure_checklist_completion
from waldur_mastermind.proposal.tests.test_panel_exports import PanelExportTestMixin

QuestionTypes = checklist_enums.QuestionTypes


def make_group(checklist, **kwargs):
    group = checklist_factories.QuestionFactory(
        checklist=checklist,
        description="Codes",
        question_type=QuestionTypes.REPEATING_GROUP,
        operator="",
        order=1,
        **kwargs,
    )
    name = checklist_factories.QuestionFactory(
        checklist=checklist,
        parent=group,
        description="Code",
        question_type=QuestionTypes.TEXT_INPUT,
        required=True,
        operator="",
        order=1,
    )
    kind = checklist_factories.QuestionFactory(
        checklist=checklist,
        parent=group,
        description="Kind",
        question_type=QuestionTypes.SINGLE_SELECT,
        operator="",
        order=2,
    )
    gpu = checklist_factories.QuestionOptionFactory(question=kind, label="GPU")
    return group, name, kind, gpu


class ApplicantFormMixin(ApiTestCaseHost):
    def setUp(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.group, self.name, self.kind, self.gpu = make_group(
            self.checklist, required=True, max_items=2
        )
        self.fixture = fixtures.ProposalFixture()
        self.fixture.call.compliance_checklist = self.checklist
        self.fixture.call.save()
        self.proposal = self.fixture.proposal
        ensure_checklist_completion(self.proposal, self.checklist)
        if not self.proposal.has_user(
            self.fixture.proposal_creator, ProposalRole.MANAGER
        ):
            self.proposal.add_user(
                self.fixture.proposal_creator,
                ProposalRole.MANAGER,
                created_by=self.fixture.proposal_creator,
            )
        self.client.force_authenticate(self.fixture.proposal_creator)

    def url(self, action):
        return factories.ProposalFactory.get_url(self.proposal) + f"{action}/"


class ApplicantFormRepeatingGroupTest(ApplicantFormMixin, test.APITestCase):
    def submit(self, rows):
        return self.client.post(
            self.url("submit_answers"),
            [{"question_uuid": self.group.uuid.hex, "answer_data": rows}],
            format="json",
        )

    def test_form_lists_the_group_with_its_questions(self):
        response = self.client.get(self.url("checklist"), {"include_all": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [group] = response.data["questions"]
        self.assertEqual(group["question_type"], QuestionTypes.REPEATING_GROUP)
        self.assertEqual(group["max_items"], 2)
        self.assertEqual(
            [child["description"] for child in group["children"]], ["Code", "Kind"]
        )
        self.assertEqual(
            [o["label"] for o in group["children"][1]["question_options"]], ["GPU"]
        )

    def test_rows_are_kept_and_unblock_submission(self):
        can_submit, _ = self.proposal.can_submit()
        self.assertFalse(can_submit)

        rows = [
            {str(self.name.uuid): "LAMMPS", self.kind.uuid.hex: [self.gpu.uuid.hex]},
            {self.name.uuid.hex: "GROMACS"},
        ]
        response = self.submit(rows)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])

        answer = checklist_models.Answer.objects.get(question=self.group)
        self.assertEqual(
            answer.answer_data,
            [
                {self.name.uuid.hex: "LAMMPS", self.kind.uuid.hex: [self.gpu.uuid.hex]},
                {self.name.uuid.hex: "GROMACS"},
            ],
        )
        self.proposal.refresh_from_db()
        can_submit, error = self.proposal.can_submit()
        self.assertTrue(can_submit, error)

        response = self.client.get(self.url("checklist"))
        [group] = response.data["questions"]
        self.assertEqual(group["existing_answer"]["answer_data"], answer.answer_data)

    def test_draft_keeps_a_row_still_being_filled_in(self):
        response = self.submit([{self.kind.uuid.hex: [self.gpu.uuid.hex]}])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["completion"]["is_completed"])
        self.proposal.refresh_from_db()
        can_submit, _ = self.proposal.can_submit()
        self.assertFalse(can_submit)

    def test_more_rows_than_allowed_are_refused(self):
        response = self.submit([{self.name.uuid.hex: "x"}] * 3)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


@ddt
class ComplianceOverviewRepeatingGroupTest(ApplicantFormMixin, test.APITestCase):
    """The call's compliance overview counts a repeating group as one
    question, answered by its rows."""

    def overview(self, codes, required):
        self.group.required = required
        self.group.save()
        if codes:
            response = self.client.post(
                self.url("submit_answers"),
                [
                    {
                        "question_uuid": self.group.uuid.hex,
                        "answer_data": [
                            {self.name.uuid.hex: code}
                            if code
                            else {self.kind.uuid.hex: [self.gpu.uuid.hex]}
                            for code in codes
                        ],
                    }
                ],
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.fixture.call)
            + "compliance_overview/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        [proposal] = [
            p for p in response.data["proposals"] if p["uuid"] == self.proposal.uuid.hex
        ]
        return response.data["checklist"], proposal["compliance"]

    @data(
        # rows, group required, group answered
        ([], True, False),
        (["LAMMPS"], True, True),
        (["LAMMPS", "GROMACS"], True, True),
        (["LAMMPS", None], True, False),  # a row without its required cell
        ([], False, False),
        (["LAMMPS"], False, True),
        (["LAMMPS", "GROMACS"], False, True),
    )
    def test_group_is_one_question_answered_by_its_rows(self, case):
        codes, required, answered = case
        checklist, compliance = self.overview(codes, required)
        self.assertEqual(checklist["total_questions"], 1)
        self.assertEqual(checklist["required_questions"], int(required))
        self.assertEqual(
            compliance["completion_percentage"], 100.0 if answered else 0.0
        )
        self.assertEqual(
            compliance["unanswered_required_count"],
            int(required and not answered),
        )
        if codes:  # the stored status is worked out when answers are saved
            self.assertEqual(compliance["is_completed"], answered or not required)


class AvailableChecklistsRepeatingGroupTest(test.APITestCase):
    def test_repeating_group_counts_as_one_question(self):
        fixture = fixtures.ProposalFixture()
        checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        checklist_factories.make_form_with_group(checklist)
        self.client.force_authenticate(fixture.staff)

        response = self.client.get(
            factories.CallFactory.get_protected_list_url(
                action="available_compliance_checklists"
            ),
            {"customer_uuid": fixture.customer.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [row] = [
            row
            for row in response.data
            if row["uuid"].replace("-", "") == checklist.uuid.hex
        ]
        self.assertEqual(row["questions_count"], 3)


class TopLevelRuleApplicantFormTest(ApplicantFormMixin, test.APITestCase):
    """A required question of the group asked only of GPU users: two rows
    without it block submission only while it is shown."""

    def setUp(self):
        super().setUp()
        self.gpus = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Uses GPUs",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        self.kind.required = True
        self.kind.save()
        checklist_factories.QuestionDependencyFactory(
            question=self.kind,
            depends_on_question=self.gpus,
            required_answer_value=True,
            operator="equals",
        )
        self.rows = [{self.name.uuid.hex: "LAMMPS"}, {self.name.uuid.hex: "GROMACS"}]

    def submit_with(self, gpus):
        return self.client.post(
            self.url("submit_answers"),
            [
                {"question_uuid": self.gpus.uuid.hex, "answer_data": gpus},
                {"question_uuid": self.group.uuid.hex, "answer_data": self.rows},
            ],
            format="json",
        )

    def test_hidden_question_does_not_block_submission(self):
        response = self.submit_with(False)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])
        self.proposal.refresh_from_db()
        can_submit, error = self.proposal.can_submit()
        self.assertTrue(can_submit, error)

    def test_shown_question_blocks_submission(self):
        response = self.submit_with(True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["completion"]["is_completed"])
        self.proposal.refresh_from_db()
        can_submit, _ = self.proposal.can_submit()
        self.assertFalse(can_submit)

    def test_form_serves_the_rule_with_the_question(self):
        response = self.client.get(self.url("checklist"), {"include_all": "true"})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        group = next(
            q
            for q in response.data["questions"]
            if q["question_type"] == QuestionTypes.REPEATING_GROUP
        )
        code, kind = group["children"]
        self.assertIsNone(code["dependencies_info"])
        self.assertEqual(
            kind["dependencies_info"]["conditions"][0]["question_uuid"],
            self.gpus.uuid.hex,
        )


class RepeatingGroupDisplayTest(test.APITestCase):
    def setUp(self):
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.group, self.name, self.kind, self.gpu = make_group(
            self.checklist, min_items=2
        )
        self.rows = [
            {self.name.uuid.hex: "LAMMPS", self.kind.uuid.hex: [self.gpu.uuid.hex]},
            {self.name.uuid.hex: "GROMACS"},
        ]

    def test_answer_is_shown_a_line_per_row(self):
        self.assertEqual(
            serializers.answer_display(self.group, self.rows),
            "Code: LAMMPS; Kind: GPU\nCode: GROMACS",
        )

    def test_export_cell_is_a_line_per_row(self):
        self.assertEqual(
            panel_exports.answer_value(self.group, self.rows),
            "Code: LAMMPS; Kind: GPU\nCode: GROMACS",
        )

    def test_export_has_a_column_for_the_group_only(self):
        fixture = fixtures.ProposalFixture()
        step = fixture.call.workflow_steps.filter(is_enabled=True).first()
        step.checklist = self.checklist
        step.save()
        columns = panel_exports.question_columns(fixture.call, call_step=step)
        self.assertEqual([c.question for c in columns], [self.group])

    def test_dry_run_answers_with_the_fewest_rows_allowed(self):
        answer = dry_run.example_answer(self.group)
        self.assertEqual(len(answer), 2)
        self.assertEqual(set(answer[0]), {self.name.uuid.hex, self.kind.uuid.hex})

    def test_dry_run_rows_keep_the_rules_across_rows(self):
        share = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Share",
            question_type=checklist_enums.QuestionTypes.NUMBER,
            min_value=0,
            operator="",
            order=3,
        )
        self.group.min_items = 3
        self.group.column_totals = [
            {"question": share.uuid.hex, "max": 100, "exact": True}
        ]
        # The totalled column must differ from row to row as well.
        self.group.unique_columns = [self.name.uuid.hex, share.uuid.hex]
        self.group.save()
        answer = dry_run.example_answer(self.group)
        self.assertEqual(len(answer), 3)
        self.assertEqual(self.group.column_rule_errors(answer), [])
        self.assertEqual(self.group.column_total_shortfalls(answer), [])

    def _number_column(self, description, order):
        return checklist_factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description=description,
            question_type=checklist_enums.QuestionTypes.NUMBER,
            min_value=0,
            operator="",
            order=order,
        )

    def test_dry_run_rows_follow_a_column_shown_by_a_share(self):
        # Hours are asked once the share is not the placeholder 1: only the
        # shares written show them, and they must then add up as well.
        share = self._number_column("Share", 3)
        hours = self._number_column("Hours", 4)
        checklist_factories.QuestionDependencyFactory(
            question=hours,
            depends_on_question=share,
            required_answer_value=1,
            operator="not_equals",
        )
        self.group.column_totals = [
            {"question": share.uuid.hex, "max": 100, "exact": True},
            {"question": hours.uuid.hex, "max": 10, "exact": True},
        ]
        self.group.save()
        answer = dry_run.example_answer(self.group)
        hidden = self.group.hidden_cells({})
        self.assertEqual(
            [hours.id in checklist_models.hidden_in(hidden, row) for row in answer],
            [False, False],
        )
        self.assertEqual(self.group.column_total_shortfalls(answer, hidden), [])
        self.assertTrue(self.group.is_group_answer_complete(answer, hidden))

    def test_dry_run_step_form_rows_follow_the_answers_of_the_form(self):
        # Cores are asked when compute is needed or in a CPU row; the dry run
        # leaves the optional "Needs compute" unanswered, so only the CPU row
        # asks for them and takes the whole total.
        cpu = checklist_factories.QuestionOptionFactory(question=self.kind, label="CPU")
        needs = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Needs compute",
            question_type=checklist_enums.QuestionTypes.BOOLEAN,
            operator="",
            order=0,
        )
        cores = self._number_column("Cores", 3)
        cores.dependency_logic_operator = checklist_enums.DependencyLogicOperators.OR
        cores.save()
        for depends_on, operator, value in (
            (needs, "equals", True),
            (self.kind, "in", [cpu.uuid.hex]),
        ):
            checklist_factories.QuestionDependencyFactory(
                question=cores,
                depends_on_question=depends_on,
                operator=operator,
                required_answer_value=value,
            )
        self.group.required = True
        self.group.column_totals = [
            {"question": cores.uuid.hex, "max": 100, "exact": True}
        ]
        self.group.unique_columns = [self.kind.uuid.hex]
        self.group.save()
        completion = checklist_models.ChecklistCompletion.objects.create(
            checklist=self.checklist, scope=fixtures.ProposalFixture().proposal
        )
        contribution = types.SimpleNamespace(
            proposal_step=types.SimpleNamespace(
                call_step=types.SimpleNamespace(checklist=self.checklist)
            ),
            ensure_checklist_completion=lambda checklist: completion,
        )
        dry_run._Run.answer_form(
            cast(Any, None), contribution, present(completion.scope).created_by
        )
        rows = completion.answers.get(question=self.group).answer_data
        hidden = self.group.hidden_cells(completion.get_latest_answers())
        self.assertEqual(
            [cores.id in checklist_models.hidden_in(hidden, row) for row in rows],
            [True, False],
        )
        self.assertEqual(rows[1][cores.uuid.hex], 100)
        self.assertTrue(self.group.is_group_answer_complete(rows, hidden))

    def test_dry_run_rows_share_a_total_among_the_rows_that_show_it(self):
        # Kind differs from row to row, and Cores is asked only of a CPU row:
        # the CPU row alone must make up the total.
        cpu = checklist_factories.QuestionOptionFactory(question=self.kind, label="CPU")
        self.gpu.order = cpu.order + 1
        self.gpu.save()
        cores = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Cores",
            question_type=checklist_enums.QuestionTypes.NUMBER,
            min_value=0,
            operator="",
            order=3,
        )
        checklist_factories.QuestionDependencyFactory(
            question=cores,
            depends_on_question=self.kind,
            required_answer_value=[cpu.uuid.hex],
            operator="in",
        )
        self.group.column_totals = [
            {"question": cores.uuid.hex, "max": 100, "exact": True}
        ]
        self.group.unique_columns = [self.kind.uuid.hex]
        self.group.save()
        answer = dry_run.example_answer(self.group)
        hidden = self.group.hidden_cells({})
        self.assertEqual(
            [cores.id in checklist_models.hidden_in(hidden, row) for row in answer],
            [False, True],
        )
        self.assertEqual(answer[0][cores.uuid.hex], 100)
        self.assertEqual(self.group.column_total_shortfalls(answer, hidden), [])
        self.assertTrue(self.group.is_group_answer_complete(answer, hidden))


class GroupCellsHiddenByTheFormTest(PanelExportTestMixin, test.APITestCase):
    """A report's "Cores" column is asked only of parallel runs, and its GPU
    model only in a GPU row. Cores typed in while the run was parallel are
    kept once it no longer is, but reviewers and exports leave them out."""

    def setUp(self):
        super().setUp()
        self.parallel = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Runs in parallel",
            question_type=QuestionTypes.BOOLEAN,
            operator="",
            order=3,
        )
        self.group, self.name, self.kind, self.gpu = make_group(self.checklist)
        self.model = self.column("GPU model", QuestionTypes.TEXT_INPUT, 3)
        self.cores = self.column("Cores", QuestionTypes.NUMBER, 4)
        for question, depends_on, operator, value in (
            (self.model, self.kind, "in", [self.gpu.uuid.hex]),
            (self.cores, self.parallel, "equals", True),
        ):
            checklist_factories.QuestionDependencyFactory(
                question=question,
                depends_on_question=depends_on,
                operator=operator,
                required_answer_value=value,
            )
        rows = [
            {
                self.name.uuid.hex: "LAMMPS",
                self.kind.uuid.hex: [self.gpu.uuid.hex],
                self.model.uuid.hex: "A100",
                self.cores.uuid.hex: 64,
            },
            {
                self.name.uuid.hex: "GROMACS",
                self.model.uuid.hex: "H100",
                self.cores.uuid.hex: 32,
            },
        ]
        self.answer(self.p_report, self.group, rows)

    def column(self, description, question_type, order):
        return checklist_factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description=description,
            question_type=question_type,
            operator="",
            order=order,
        )

    def export_cell(self):
        header, *body = self.rows(self.fixture.call_manager, "export-evaluations")
        report = next(
            row for row in body if row[header.index("Comment")] == "Strong case"
        )
        return report[header.index("Individual reports: Codes")]

    def reviewer_display(self):
        answers = serializers.StepContributionWithAnswersSerializer().get_answers(
            self.p_report
        )
        return next(
            answer["answer_display"]
            for answer in answers
            if answer["question_uuid"] == str(self.group.uuid)
        )

    def test_cells_hidden_by_the_form_are_left_out(self):
        self.answer(self.p_report, self.parallel, False)
        expected = "Code: LAMMPS; Kind: GPU; GPU model: A100\nCode: GROMACS"
        self.assertEqual(self.export_cell(), expected)
        self.assertEqual(self.reviewer_display(), expected)

    def test_cells_shown_by_the_form_are_kept(self):
        self.answer(self.p_report, self.parallel, True)
        expected = (
            "Code: LAMMPS; Kind: GPU; GPU model: A100; Cores: 64\n"
            "Code: GROMACS; Cores: 32"
        )
        self.assertEqual(self.export_cell(), expected)
        self.assertEqual(self.reviewer_display(), expected)
