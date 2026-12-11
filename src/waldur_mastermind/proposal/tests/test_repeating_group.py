"""A repeating group in the forms of a call: the applicant's form and the
forms of its workflow steps."""

from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_mastermind.proposal import dry_run, panel_exports, serializers
from waldur_mastermind.proposal.tests import factories, fixtures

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


class ApplicantFormMixin:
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
        self.proposal.ensure_checklist_completion_for(self.checklist)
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
