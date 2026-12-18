"""Workflow versions: where a call came from, its history and what changed."""

import copy
import datetime
from unittest import mock

from django.test import SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.server import openapi_settings
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_templates,
    models,
    views,
    workflow_diff,
    workflow_versions,
)
from waldur_mastermind.proposal.enums import CallStates
from waldur_mastermind.proposal.tests import factories, fixtures

Reasons = models.WorkflowVersion.Reasons


def step(key, order, **values):
    return {
        "key": key,
        "name": key.capitalize(),
        "kind": "decision",
        "outcome_set": "eligibility",
        "completer": "call_manager",
        "order": order,
        **values,
    }


def document(*steps, **call):
    return {
        "schema_version": 3,
        "call": {"name": "Call", **call},
        "proposal_roles": [],
        "workflow_steps": list(steps),
    }


def changed(changes, key):
    return next(s for s in changes["steps"] if s["key"] == key)


class DiffTest(SimpleTestCase):
    def test_a_rename_is_a_cosmetic_change(self):
        old = document(step("check", 0))
        new = document(step("check", 0, name="Eligibility check"))
        entry = changed(workflow_diff.diff(old, new), "check")
        self.assertEqual(entry["change"], "changed")
        self.assertEqual(entry["kind"], "cosmetic")
        self.assertEqual(entry["old_name"], "Check")
        self.assertEqual(entry["fields"][0]["field"], "name")

    def test_a_field_change_is_behaviour(self):
        old = document(step("check", 0, duration_in_days=7))
        new = document(step("check", 0, duration_in_days=14))
        entry = changed(workflow_diff.diff(old, new), "check")
        self.assertEqual(entry["kind"], "behaviour")
        self.assertEqual(
            (entry["fields"][0]["old"], entry["fields"][0]["new"]), (7, 14)
        )

    def test_values_written_two_ways_are_the_same(self):
        old = document(step("check", 0, min_score_threshold="3.0"))
        new = document(step("check", 0, min_score_threshold="3.00"))
        self.assertEqual(workflow_diff.diff(old, new)["steps"], [])
        # A template leaves defaults out; an export carries them.
        self.assertEqual(
            workflow_diff.diff(
                document(step("check", 0)),
                document(step("check", 0, is_enabled=True, blind_review=False)),
            )["steps"],
            [],
        )

    def test_sets_report_members_added_and_removed(self):
        old = document(step("a", 0), step("b", 1), step("c", 2, input_steps=["a"]))
        new = document(step("a", 0), step("b", 1), step("c", 2, input_steps=["b"]))
        field = changed(workflow_diff.diff(old, new), "c")["fields"][0]
        self.assertEqual(field["field"], "input_steps")
        self.assertEqual((field["added"], field["removed"]), (["b"], ["a"]))

    def test_notification_rules_are_keyed(self):
        rule = {"trigger": "step_started", "recipient": "applicant"}
        old = document(step("a", 0, notification_rules=[rule]))
        new = document(
            step(
                "a",
                0,
                notification_rules=[
                    {**rule, "is_enabled": False},
                    {"trigger": "step_completed", "recipient": "applicant"},
                ],
            )
        )
        fields = changed(workflow_diff.diff(old, new), "a")["fields"]
        self.assertIn("step_completed/applicant//", fields[0]["added"])
        self.assertEqual(
            fields[1]["field"],
            "notification_rules[step_started/applicant//].is_enabled",
        )

    def test_criteria_weigh_1_unless_they_say_otherwise(self):
        # A template leaves the weight out; an export carries it.
        old = document(step("a", 0, criteria=[{"name": "Merit", "order": 0}]))
        same = document(
            step("a", 0, criteria=[{"name": "Merit", "order": 0, "weight": 1}])
        )
        self.assertEqual(workflow_diff.diff(old, same)["steps"], [])
        heavier = document(
            step("a", 0, criteria=[{"name": "Merit", "order": 0, "weight": 3}])
        )
        field = changed(workflow_diff.diff(old, heavier), "a")["fields"][0]
        self.assertEqual(field["field"], "criteria[Merit].weight")
        self.assertEqual(
            (field["old"], field["new"], field["kind"]), (1, 3, "behaviour")
        )

    def test_steps_added_and_removed(self):
        old = document(step("a", 0), step("b", 1))
        new = document(step("a", 0), step("c", 1))
        changes = workflow_diff.diff(old, new)
        self.assertEqual(changed(changes, "c")["change"], "added")
        self.assertEqual(changed(changes, "b")["change"], "removed")
        self.assertEqual(changes["summary"]["steps_added"], 1)

    def test_inserting_a_step_moves_no_other(self):
        old = document(step("a", 0), step("b", 1), step("c", 2))
        new = document(step("a", 0), step("x", 1), step("b", 2), step("c", 3))
        changes = workflow_diff.diff(old, new)
        self.assertEqual([s["key"] for s in changes["steps"]], ["x"])

    def test_a_swap_moves_one_step(self):
        old = document(step("a", 0), step("b", 1), step("c", 2))
        new = document(step("b", 0), step("a", 1), step("c", 2))
        changes = workflow_diff.diff(old, new)
        moved = [s["key"] for s in changes["steps"] if s["moved"]]
        self.assertEqual(len(moved), 1)
        self.assertEqual(changes["steps"][0]["change"], "moved")
        self.assertEqual(changes["steps"][0]["kind"], "behaviour")

    def test_call_settings_are_diffed_flat(self):
        changes = workflow_diff.diff(
            document(step("a", 0), target_decision_days=30, description="A"),
            document(step("a", 0), target_decision_days=45, description="B"),
        )
        kinds = {c["field"]: c["kind"] for c in changes["call"]}
        self.assertEqual(
            kinds, {"target_decision_days": "behaviour", "description": "cosmetic"}
        )

    def form_fields(self, old, new):
        """The changes of a form between two lists of its questions."""
        changes = workflow_diff.diff(
            *(
                {**document(), "checklists": [{"name": "Form", "questions": questions}]}
                for questions in (old, new)
            )
        )
        return [
            (field["field"], field["old"], field["new"])
            for form in changes["forms"]
            for field in form["fields"]
        ]

    def test_question_added_above_a_section_changes_no_other(self):
        def questions(section):
            return [
                {"description": "Team", "question_type": "section"},
                {"description": "Lead", "section": section},
            ]

        added = {"description": "Summary"}
        self.assertEqual(
            self.form_fields(questions(0), [added, *questions(1)]),
            [("questions", None, "Summary")],
        )

    def test_question_moved_to_another_section_names_both(self):
        def questions(section):
            return [
                {"description": "Team", "question_type": "section"},
                {"description": "Budget", "question_type": "section"},
                {"description": "Lead", "section": section},
            ]

        self.assertEqual(
            self.form_fields(questions(0), questions(1)),
            [("questions[Lead].section", "Team (section)", "Budget (section)")],
        )

    def step_form(self, *above, verdict=0, group=4):
        """The issue's form: a condition on "Verdict" and a repeating group
        "Team members" with a column "Name", below the questions ``above``."""
        return [
            *above,
            {"description": "Verdict", "question_type": "select_one"},
            {"description": "Other verdict", "question_type": "select_one"},
            {
                "description": "Revisions needed",
                "dependencies": [
                    {
                        "depends_on": verdict,
                        "operator": "equals",
                        "required_answer_value": ["Revise"],
                    }
                ],
            },
            {"description": "Partners", "question_type": "repeating_group"},
            {"description": "Team members", "question_type": "repeating_group"},
            {"description": "Name", "parent": group},
        ]

    def test_question_added_above_a_condition_and_a_group_changes_no_other(self):
        added = {"description": "Summary", "question_type": "number"}
        self.assertEqual(
            self.form_fields(
                self.step_form(), self.step_form(added, verdict=1, group=5)
            ),
            [("questions", None, "Summary")],
        )

    def test_question_moved_past_its_dependent_changes_only_the_order(self):
        verdict = {"description": "Verdict", "question_type": "select_one"}

        def revisions(depends_on):
            return {
                "description": "Revisions needed",
                "dependencies": [{"depends_on": depends_on}],
            }

        self.assertEqual(
            self.form_fields([verdict, revisions(0)], [revisions(1), verdict]),
            [
                (
                    "question_order",
                    ["Verdict", "Revisions needed"],
                    ["Revisions needed", "Verdict"],
                )
            ],
        )

    def test_question_removed_above_a_condition_and_a_group_changes_no_other(self):
        removed = {"description": "Summary", "question_type": "number"}
        self.assertEqual(
            self.form_fields(
                self.step_form(removed, verdict=1, group=5), self.step_form()
            ),
            [("questions", "Summary", None)],
        )

    def test_condition_pointed_at_another_question_names_both(self):
        fields = self.form_fields(self.step_form(), self.step_form(verdict=1))
        self.assertEqual(
            [
                (f, [d["depends_on"] for d in old], [d["depends_on"] for d in new])
                for f, old, new in fields
            ],
            [
                (
                    "questions[Revisions needed].dependencies",
                    ["Verdict"],
                    ["Other verdict"],
                )
            ],
        )

    def test_column_moved_to_another_group_names_both(self):
        self.assertEqual(
            self.form_fields(self.step_form(), self.step_form(group=3)),
            [("questions[Name].parent", "Team members", "Partners")],
        )

    def test_condition_on_one_of_two_questions_of_the_same_text_is_told_apart(self):
        def questions(depends_on):
            return [
                {"description": "Comments"},
                {"description": "Comments"},
                {
                    "description": "Details",
                    "dependencies": [{"depends_on": depends_on}],
                },
            ]

        fields = self.form_fields(questions(0), questions(1))
        self.assertEqual(
            [(f, old[0]["depends_on"], new[0]["depends_on"]) for f, old, new in fields],
            [("questions[Details].dependencies", "Comments", "Comments (2)")],
        )

    def test_a_position_pointing_at_no_question_is_compared_as_it_is(self):
        self.assertEqual(
            self.form_fields(self.step_form(verdict=99), self.step_form(verdict=99)),
            [],
        )
        fields = self.form_fields(self.step_form(), self.step_form(verdict=99))
        self.assertEqual(
            [(f, old[0]["depends_on"], new[0]["depends_on"]) for f, old, new in fields],
            [("questions[Revisions needed].dependencies", "Verdict", 99)],
        )

    def test_column_rules_name_their_column(self):
        def questions(column, *above):
            group = len(above)
            return [
                *above,
                {
                    "description": "Team members",
                    "question_type": "repeating_group",
                    "unique_columns": [column + group],
                    "column_totals": [{"question": column + group, "max": 10}],
                },
                {"description": "Name", "parent": group},
                {"description": "Name", "parent": group},
            ]

        added = {"description": "Summary"}
        self.assertEqual(
            self.form_fields(questions(1), questions(1, added)),
            [("questions", None, "Summary")],
        )
        self.assertEqual(
            [f[0] for f in self.form_fields(questions(1), questions(2))],
            [
                "questions[Team members].column_totals",
                "questions[Team members].unique_columns",
            ],
        )
        self.assertEqual(
            self.form_fields(questions(1), questions(2))[1][1:],
            (["Name"], ["Name (2)"]),
        )

    def test_condition_that_makes_a_question_required_names_its_question(self):
        def questions(position, *above, value=("A", "B")):
            return [
                *above,
                {"description": "Verdict"},
                {"description": "Budget"},
                {
                    "description": "Details",
                    "required_when_question": position,
                    "required_when_operator": "in",
                    "required_when_value": list(value),
                },
            ]

        # The same question, moved down by one added above it.
        added = {"description": "Summary"}
        self.assertEqual(
            self.form_fields(questions(0), questions(1, added)),
            [("questions", None, "Summary")],
        )
        self.assertEqual(
            self.form_fields(questions(0), questions(1)),
            [("questions[Details].required_when_question", "Verdict", "Budget")],
        )
        self.assertEqual(
            self.form_fields(questions(0), questions(0, value=("B", "A"))), []
        )

    def test_conditions_are_compared_regardless_of_order(self):
        def questions(*positions):
            return [
                {"description": "Verdict"},
                {"description": "Budget"},
                {
                    "description": "Details",
                    "dependency_logic_operator": "or",
                    "dependencies": [{"depends_on": p} for p in positions],
                },
            ]

        self.assertEqual(self.form_fields(questions(0, 1), questions(1, 0, 1)), [])
        self.assertEqual(
            [f for f, _, _ in self.form_fields(questions(0, 1), questions(0))],
            ["questions[Details].dependencies"],
        )

    def groups(self, *groups):
        """Repeating groups, each given as its text and its columns' texts."""
        questions = []
        for group, *columns in groups:
            parent = len(questions)
            questions.append({"description": group, "question_type": "repeating_group"})
            questions += [{"description": c, "parent": parent} for c in columns]
        return questions

    def test_columns_of_the_same_text_are_matched_within_their_group(self):
        a, b, added = ("A", "Name"), ("B", "Name"), ("New", "Name")
        expected = [("questions", None, "New"), ("questions", None, "Name (New)")]
        self.assertEqual(
            self.form_fields(self.groups(a, b), self.groups(added, a, b)), expected
        )
        # "Name" is in one group only before the change.
        self.assertEqual(
            self.form_fields(self.groups(a), self.groups(added, a)), expected
        )
        self.assertEqual(
            self.form_fields(self.groups(added, a, b), self.groups(a, b)),
            [("questions", "New", None), ("questions", "Name (New)", None)],
        )

    def test_column_of_a_shared_text_moved_to_another_group_names_both(self):
        self.assertEqual(
            self.form_fields(
                self.groups(("A", "Name"), ("B", "Name"), ("C",)),
                self.groups(("A", "Name"), ("B",), ("C", "Name")),
            )[0],
            ("questions[Name (C)].parent", "B", "C"),
        )

    def test_reworded_group_changes_no_column(self):
        for other in [(), (("Partners", "Name"),)]:
            self.assertEqual(
                self.form_fields(
                    self.groups(("Team members", "Name", "Email"), *other),
                    self.groups(("Team member", "Name", "Email"), *other),
                ),
                [
                    ("questions", None, "Team member"),
                    ("questions", "Team members", None),
                ],
            )

    def test_reworded_column_changes_no_rule(self):
        # Another group's column keeps the text.
        partners = ("Partners", "Name")
        old = self.groups(("Team", "Name", "Share"), partners)
        new = self.groups(("Team", "Full name", "Share"), partners)
        for questions in (old, new):
            questions[0]["unique_columns"] = [1]
        self.assertEqual(
            self.form_fields(old, new),
            [("questions", None, "Full name"), ("questions", "Name (Team)", None)],
        )

    def test_reworded_question_changes_no_condition_on_it(self):
        def questions(text, answer="Revise", **settings):
            return [
                {"description": text, **settings},
                {
                    "description": "Details",
                    "dependencies": [
                        {"depends_on": 0, "required_answer_value": answer}
                    ],
                },
            ]

        reworded = [("questions", None, "Verdict?"), ("questions", "Verdict", None)]
        self.assertEqual(
            self.form_fields(questions("Verdict"), questions("Verdict?")), reworded
        )
        # A change of the condition itself is still reported, as is pointing
        # it at a question that is not the same one reworded.
        for new in (
            questions("Verdict?", answer="Reject"),
            questions("Verdict?", question_type="number"),
        ):
            fields = self.form_fields(questions("Verdict"), new)
            self.assertEqual(fields[:2], reworded)
            self.assertEqual(
                [
                    (f, old[0]["depends_on"], new[0]["depends_on"])
                    for f, old, new in fields[2:]
                ],
                [("questions[Details].dependencies", "Verdict", "Verdict?")],
            )

    def test_condition_moved_from_a_removed_question_is_reported(self):
        details = {"description": "Details"}
        old = [
            {"description": "Verdict"},
            {"description": "Budget"},
            {**details, "dependencies": [{"depends_on": 0}]},
        ]
        new = [
            {"description": "Budget"},
            {**details, "dependencies": [{"depends_on": 0}]},
        ]
        self.assertEqual(
            [f for f, _, _ in self.form_fields(old, new)],
            ["questions", "questions[Details].dependencies"],
        )

    def test_column_rules_are_compared_regardless_of_order(self):
        def questions(*positions, **rule):
            form = self.groups(("Team", "Hours", "Share"))
            form[0]["unique_columns"] = list(positions)
            form[0]["column_totals"] = [
                {"question": p, "max": 10, **rule} for p in positions
            ]
            return form

        self.assertEqual(self.form_fields(questions(1, 2), questions(2, 1)), [])
        # A rule that leaves "exact" out is not exact.
        self.assertEqual(self.form_fields(questions(1), questions(1, exact=False)), [])
        self.assertEqual(
            [f for f, _, _ in self.form_fields(questions(1), questions(1, exact=True))],
            ["questions[Team].column_totals"],
        )

    def test_conditions_written_two_ways_are_the_same(self):
        def questions(*answers, **condition):
            return [
                {"description": "Verdict"},
                {
                    "description": "Details",
                    "dependencies": [
                        {
                            "depends_on": 0,
                            "required_answer_value": list(answers),
                            **condition,
                        }
                    ],
                },
            ]

        self.assertEqual(
            self.form_fields(
                questions("a", "b", operator="in"), questions("b", "a", operator="in")
            ),
            [],
        )
        self.assertEqual(
            self.form_fields(questions("a"), questions("a", operator="equals")), []
        )
        self.assertEqual(
            [
                f
                for f, _, _ in self.form_fields(
                    questions("a"), questions("a", operator="not_equals")
                )
            ],
            ["questions[Details].dependencies"],
        )

    def test_a_parent_pointing_at_no_question_is_compared_as_it_is(self):
        for parent in ([1], {"group": 1}, 99, True):
            old = [{"description": "Name", "parent": parent}]
            new = [{"description": "Summary"}, *old]
            self.assertEqual(
                self.form_fields(old, new), [("questions", None, "Summary")]
            )

    def test_section_named_like_a_question_is_compared_on_its_own(self):
        def questions(operator):
            return [
                {
                    "description": "Budget",
                    "question_type": "section",
                    "dependency_logic_operator": operator,
                },
                {"description": "Budget", "question_type": "number"},
            ]

        self.assertEqual(
            self.form_fields(questions("and"), questions("or")),
            [("questions[Budget (section)].dependency_logic_operator", "and", "or")],
        )

    def test_questions_of_the_same_text_are_compared_one_by_one(self):
        def questions(required):
            return [
                {"description": "Comments", "required": required},
                {"description": "Comments"},
            ]

        self.assertEqual(
            self.form_fields(questions(False), questions(True)),
            [("questions[Comments].required", False, True)],
        )


class TemplateVersionTest(test.APITestCase):
    def setUp(self):
        # The system roles a call is seeded with exist before a template's
        # trial import creates (and rolls back) a call of its own.
        self.fixture = fixtures.ProposalFixture()
        self.organizer = self.fixture.call_organizer_user
        self.fixture.new_call
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.template = models.CallTemplate.objects.create(
            name="Template",
            document=call_templates.load("extreme_scale"),
            schema_version=3,
        )

    def test_editing_the_document_increments_the_version(self):
        document = copy.deepcopy(self.template.document)
        document["workflow_steps"][0]["duration_in_days"] = 99
        self.template.document = document
        self.template.save()
        self.assertEqual(self.template.version, 2)

    def test_name_description_and_publication_do_not(self):
        self.template.name = "Renamed"
        self.template.is_published = True
        self.template.description = "Other"
        self.template.save()
        self.template.refresh_from_db()
        self.assertEqual(self.template.version, 1)

    def test_api_edits_record_versions_for_staff_only(self):
        url = "http://testserver" + reverse(
            "call-template-detail", kwargs={"uuid": self.template.uuid.hex}
        )
        document = copy.deepcopy(self.template.document)
        document["workflow_steps"][0]["duration_in_days"] = 99
        self.client.force_authenticate(self.staff)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, {"document": document}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        versions = list(workflow_versions.owner_versions(self.template))
        self.assertEqual([v.number for v in versions], [2])
        versions_url = url + "workflow-versions/"
        self.assertEqual(self.client.get(versions_url).status_code, status.HTTP_200_OK)
        diff = self.client.get(url + "workflow-diff/?from=2&to=current")
        self.assertEqual(diff.status_code, status.HTTP_200_OK, diff.data)
        self.template.is_published = True
        self.template.save()
        self.client.force_authenticate(self.organizer)
        self.assertEqual(
            self.client.get(versions_url).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_loading_a_preset_records_the_first_version(self):
        call_templates.load_presets(["extreme_scale"])
        template = models.CallTemplate.objects.get(name="Extreme Scale Access")
        version = workflow_versions.owner_versions(template).get()
        self.assertEqual(version.reason, Reasons.CREATED)
        self.assertEqual(version.number, 1)


class CreatedFromTemplateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.user = self.fixture.call_organizer_user

    def create(self, name):
        template = models.CallTemplate.objects.create(
            name=name,
            document=call_templates.load(name),
            schema_version=3,
            is_published=True,
        )
        workflow_versions.record(template)
        self.client.force_authenticate(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.CallFactory.get_protected_list_url("import_call"),
                {
                    "manager": self.fixture.manager.uuid.hex,
                    "template": template.uuid.hex,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return template, models.Call.objects.get(uuid=response.data["call_uuid"])

    def test_the_call_remembers_its_template_and_baseline(self):
        template, call = self.create("extreme_scale")
        self.assertEqual((call.template, call.template_version), (template, 1))
        versions = list(workflow_versions.owner_versions(call))
        self.assertEqual(versions[0].reason, Reasons.CREATED_FROM_TEMPLATE)
        self.assertEqual(versions[0].document, template.document)
        self.assertEqual(versions[1].reason, Reasons.IMPORTED)

    def test_an_unchanged_call_has_no_behaviour_changes_from_any_template(self):
        for name in call_templates.names():
            with self.subTest(template=name):
                _, call = self.create(name)
                changes = workflow_diff.diff(
                    workflow_versions.resolve(call, "template"),
                    workflow_versions.call_document(call),
                )
                behaviour = [
                    (s["key"], [f["field"] for f in s["fields"]])
                    for s in changes["steps"]
                    + changes["proposal_roles"]
                    + changes["forms"]
                    if s["kind"] == "behaviour"
                ] + [c["field"] for c in changes["call"] if c["kind"] == "behaviour"]
                self.assertEqual(behaviour, [])

    def test_changes_from_template_endpoint(self):
        template, call = self.create("extreme_scale")
        step = call.workflow_steps.get(key="administrative_check")
        url = factories.CallWorkflowStepFactory.get_url(call, step)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(url, {"duration_in_days": 30})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.get(
            factories.CallFactory.get_protected_url(call, "workflow-diff")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["template"]["name"], template.name)
        entry = changed(response.data["changes"], "administrative_check")
        self.assertEqual(entry["fields"][0]["field"], "duration_in_days")
        check = self.client.get(
            factories.CallFactory.get_protected_url(call, "workflow-check")
        )
        deviations = [
            f for f in check.data["findings"] if f["code"] == "deviates_from_template"
        ]
        self.assertEqual([f["step"] for f in deviations], ["administrative_check"])

    def test_the_latest_template_only_while_it_is_published(self):
        template, call = self.create("extreme_scale")
        url = (
            factories.CallFactory.get_protected_url(call, "workflow-diff")
            + "?from=template&to=template_latest"
        )
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        template.is_published = False
        template.save()
        self.assertEqual(self.client.get(url).status_code, status.HTTP_400_BAD_REQUEST)


class RecordingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.new_call
        self.user = self.fixture.staff
        self.step = self.call.workflow_steps.filter(is_enabled=True).first()

    def patch(self, values, user=None):
        self.client.force_authenticate(user or self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                factories.CallWorkflowStepFactory.get_url(self.call, self.step), values
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def numbers(self):
        return list(
            workflow_versions.owner_versions(self.call).values_list("number", "reason")
        )

    def test_a_step_edit_records_a_version_only_when_the_document_changes(self):
        workflow_versions.ensure_baseline(self.call)
        self.patch({"duration_in_days": 30})
        self.assertEqual(self.numbers(), [(1, Reasons.IMPORTED), (2, Reasons.EDITED)])
        self.patch({"duration_in_days": 30})
        self.assertEqual(len(self.numbers()), 2)

    def test_draft_edits_by_one_user_coalesce(self):
        workflow_versions.ensure_baseline(self.call)
        self.patch({"duration_in_days": 30})
        self.patch({"duration_in_days": 31})
        versions = list(workflow_versions.owner_versions(self.call))
        self.assertEqual(len(versions), 2)
        self.assertEqual(versions[1].summary["steps_changed"], 1)
        with freeze_time(timezone.now() + datetime.timedelta(minutes=20)):
            self.patch({"duration_in_days": 32})
        self.assertEqual(len(self.numbers()), 3)
        other = structure_factories.UserFactory(is_staff=True)
        self.patch({"duration_in_days": 33}, user=other)
        self.assertEqual(len(self.numbers()), 4)

    def test_after_activation_every_edit_is_kept(self):
        workflow_versions.ensure_baseline(self.call)
        self.call.state = CallStates.ACTIVE
        self.call.save()
        self.patch({"duration_in_days": 30})
        self.patch({"duration_in_days": 31})
        self.assertEqual(len(self.numbers()), 3)

    def test_every_write_action_is_classified(self):
        viewset = views.ProtectedCallViewSet
        actions = {"create", "update", "partial_update", "destroy"}
        for extra in viewset.get_extra_actions():
            if set(extra.mapping) - {"get", "head", "options"}:
                actions.add(extra.__name__)
        for name in dir(viewset):
            if not name.startswith("_") and (
                name.endswith("_detail") or name.endswith("_round")
            ):
                actions.add(name)
        classified = (
            viewset.VERSIONED_ACTIONS
            | viewset.VERSION_SELF_RECORDING_ACTIONS
            | viewset.VERSION_EXEMPT_ACTIONS
        )
        self.assertEqual(actions - classified, set())
        self.assertEqual(
            viewset.VERSIONED_ACTIONS & viewset.VERSION_EXEMPT_ACTIONS, set()
        )

    def test_a_panel_written_through_the_api_records_a_version(self):
        workflow_versions.ensure_baseline(self.call)
        self.client.force_authenticate(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.CallFactory.get_protected_url(self.call, "panels"),
                {"name": "Earth System Sciences"},
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        version = workflow_versions.owner_versions(self.call).last()
        self.assertEqual(version.number, 2)
        self.assertEqual(
            [panel["name"] for panel in version.document["panels"]],
            ["Earth System Sciences"],
        )

    def test_a_versioned_write_path_records(self):
        self.client.force_authenticate(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                factories.CallFactory.get_protected_url(self.call),
                {"target_decision_days": 40},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        version = workflow_versions.owner_versions(self.call).last()
        self.assertEqual(version.document["call"]["target_decision_days"], 40)

    def test_a_failed_write_records_nothing(self):
        with mock.patch.object(workflow_versions, "record") as record:
            self.client.force_authenticate(self.user)
            with self.captureOnCommitCallbacks(execute=True):
                self.client.patch(
                    factories.CallWorkflowStepFactory.get_url(self.call, self.step),
                    {"outcome_set": "nonsense"},
                )
            record.assert_not_called()


class VersionEndpointsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call

    def test_call_team_staff_and_support_read_the_history(self):
        url = factories.CallFactory.get_protected_url(self.call, "workflow-versions")
        for user in (
            self.fixture.call_manager,
            self.fixture.staff,
            structure_factories.UserFactory(is_support=True),
        ):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data[0]["number"], 1)
        detail = url + "1/"
        self.assertEqual(self.client.get(detail).status_code, status.HTTP_200_OK)
        for user in (
            self.fixture.panel_member,
            self.fixture.reviewer_1,
            self.fixture.proposal_creator,
            structure_factories.UserFactory(),
        ):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                for target in (
                    url,
                    detail,
                    factories.CallFactory.get_protected_url(self.call, "workflow-diff"),
                ):
                    self.assertEqual(
                        self.client.get(target).status_code, status.HTTP_404_NOT_FOUND
                    )

    def test_unknown_versions_are_refused(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CallFactory.get_protected_url(self.call, "workflow-diff")
        self.assertEqual(
            self.client.get(url + "?from=7").status_code, status.HTTP_400_BAD_REQUEST
        )
        self.assertEqual(
            self.client.get(url + "?from=1&to=current").status_code,
            status.HTTP_200_OK,
        )


class SchemaNamesTest(SimpleTestCase):
    def test_the_reason_enum_name_follows_the_model(self):
        self.assertEqual(
            tuple(
                openapi_settings.SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"][
                    "WorkflowVersionReason"
                ]
            ),
            tuple(Reasons.CHOICES),
        )
