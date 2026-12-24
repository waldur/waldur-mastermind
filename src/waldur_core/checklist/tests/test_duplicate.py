from typing import Any, cast
from unittest import mock

from rest_framework import exceptions, status, test

from waldur_core.checklist import enums, models, utils
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

SINGLE = enums.QuestionTypes.SINGLE_SELECT
GROUP = enums.QuestionTypes.REPEATING_GROUP
SECTION = enums.QuestionTypes.SECTION
NUMBER = enums.QuestionTypes.NUMBER


def _refuse_all(checklist):
    raise exceptions.ValidationError("The checklist is locked.")


class FormMixin:
    """A form with a select question, a question shown for one of its
    options, a section and a repeating group with rules across rows."""

    def make_form(self):
        self.customer = structure_factories.CustomerFactory()
        self.checklist = factories.ChecklistFactory(
            name="Form",
            description="About the form",
            checklist_type=enums.ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.customer,
        )
        self.select = factories.QuestionFactory(
            checklist=self.checklist,
            order=0,
            question_type=SINGLE,
            operator="equals",
            description="Kind",
        )
        self.yes = factories.QuestionOptionFactory(
            question=self.select, label="Yes", order=0
        )
        self.no = factories.QuestionOptionFactory(
            question=self.select, label="No", order=1
        )
        self.select.review_answer_value = [self.yes.uuid.hex]
        self.select.save()
        self.section = factories.QuestionFactory(
            checklist=self.checklist,
            order=1,
            question_type=SECTION,
            operator="",
            description="Details",
        )
        self.detail = factories.QuestionFactory(
            checklist=self.checklist,
            order=2,
            section=self.section,
            description="Why",
        )
        self.dependency = factories.QuestionDependencyFactory(
            question=self.detail,
            depends_on_question=self.select,
            operator="equals",
            required_answer_value=str(self.yes.uuid),
        )
        self.group = factories.QuestionFactory(
            checklist=self.checklist,
            order=3,
            question_type=GROUP,
            operator="",
            description="Members",
        )
        self.share = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            order=0,
            question_type=NUMBER,
            operator="",
            description="Share",
        )
        self.group.column_totals = [
            {"question": self.share.uuid.hex, "max": "100", "exact": True}
        ]
        self.group.unique_columns = [str(self.share.uuid)]
        self.group.save()
        self.last = factories.QuestionFactory(
            checklist=self.checklist, order=4, description="Last"
        )


class ChecklistDuplicateTest(FormMixin, test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.make_form()
        self.url = factories.ChecklistFactory.get_admin_url(self.checklist) + (
            "duplicate/"
        )

    def duplicate(self, user):
        self.client.force_authenticate(user)
        return self.client.post(self.url)

    def test_staff_can_duplicate_a_checklist(self):
        response = self.duplicate(self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = models.Checklist.objects.get(uuid=response.data["uuid"])
        self.assertEqual(copy.name, "Form (copy)")
        self.assertEqual(copy.description, "About the form")
        self.assertEqual(copy.checklist_type, self.checklist.checklist_type)
        self.assertEqual(copy.organization, self.customer)

    def test_owner_cannot_duplicate_a_checklist(self):
        response = self.duplicate(self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(models.Checklist.objects.count(), 1)

    def test_a_locked_checklist_can_be_duplicated(self):
        with mock.patch.object(utils, "CHECKLIST_EDIT_GUARDS", [_refuse_all]):
            response = self.duplicate(self.fixture.staff)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_the_copy_points_at_its_own_questions_and_options(self):
        response = self.duplicate(self.fixture.staff)
        copy = models.Checklist.objects.get(uuid=response.data["uuid"])
        questions = {q.description: q for q in copy.questions.all()}

        self.assertEqual(
            sorted(questions), ["Details", "Kind", "Last", "Members", "Share", "Why"]
        )
        self.assertTrue(
            all(q.pk != self.select.pk for q in questions.values()),
        )
        select = questions["Kind"]
        options = {o.label: o for o in select.question_options.all()}
        self.assertEqual(list(options), ["Yes", "No"])
        self.assertNotEqual(options["Yes"].uuid, self.yes.uuid)
        self.assertEqual(select.review_answer_value, [options["Yes"].uuid.hex])

        detail = questions["Why"]
        self.assertEqual(detail.section, questions["Details"])
        dependency = detail.dependencies.get()
        self.assertEqual(dependency.depends_on_question, select)
        self.assertEqual(dependency.required_answer_value, str(options["Yes"].uuid))

        group, share = questions["Members"], questions["Share"]
        self.assertEqual(share.parent, group)
        self.assertEqual(
            group.column_totals,
            [{"question": share.uuid.hex, "max": "100", "exact": True}],
        )
        self.assertEqual(group.unique_columns, [share.uuid.hex])
        self.assertEqual(
            [
                q.description
                for q in copy.questions.filter(parent=None).order_by("order")
            ],
            ["Kind", "Details", "Why", "Members", "Last"],
        )

    def test_the_copy_and_the_original_are_independent(self):
        response = self.duplicate(self.fixture.staff)
        copy = models.Checklist.objects.get(uuid=response.data["uuid"])

        copy.questions.filter(description="Why").update(description="Changed")
        self.select.question_options.filter(label="No").delete()

        self.assertTrue(self.checklist.questions.filter(description="Why").exists())
        self.assertEqual(
            models.QuestionOption.objects.filter(
                question__checklist=copy, label="No"
            ).count(),
            1,
        )
        self.assertEqual(self.checklist.questions.count(), 6)
        self.assertEqual(models.QuestionDependency.objects.count(), 2)

    def test_answers_are_not_copied(self):
        factories.AnswerFactory(question=self.detail)

        response = self.duplicate(self.fixture.staff)

        copy = models.Checklist.objects.get(uuid=response.data["uuid"])
        self.assertFalse(models.Answer.objects.filter(question__checklist=copy))


class QuestionDuplicateTest(FormMixin, test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.make_form()

    def duplicate(self, question, user=None):
        self.client.force_authenticate(user or self.fixture.staff)
        return self.client.post(
            factories.QuestionFactory.get_admin_url(question, "duplicate")
        )

    def top_level(self):
        return list(
            self.checklist.questions.filter(parent=None)
            .order_by("order", "id")
            .values_list("description", flat=True)
        )

    def test_the_copy_sits_right_after_the_original(self):
        response = self.duplicate(self.select)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            self.top_level(),
            ["Kind", "Kind (copy)", "Details", "Why", "Members", "Last"],
        )
        copy = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(copy.checklist, self.checklist)
        self.assertEqual(
            list(self.checklist.questions.filter(parent=None).order_by("order", "id"))[
                1
            ],
            copy,
        )

    def test_the_copy_follows_the_original_when_orders_tie(self):
        self.checklist.questions.filter(parent=None).update(order=0)

        response = self.duplicate(self.section)

        copy = models.Question.objects.get(uuid=response.data["uuid"])
        ordered = list(
            self.checklist.questions.filter(parent=None).order_by("order", "id")
        )
        self.assertEqual(ordered.index(copy), ordered.index(self.section) + 1)
        self.assertEqual(
            [q.description for q in ordered],
            ["Kind", "Details", "Details (copy)", "Why", "Members", "Last"],
        )

    def test_the_copy_keeps_its_options_and_own_conditions(self):
        response = self.duplicate(self.detail)
        copy = models.Question.objects.get(uuid=response.data["uuid"])

        self.assertEqual(copy.section, self.section)
        dependency = copy.dependencies.get()
        self.assertEqual(dependency.depends_on_question, self.select)
        self.assertEqual(dependency.required_answer_value, str(self.yes.uuid))

        response = self.duplicate(self.select)
        copy = models.Question.objects.get(uuid=response.data["uuid"])
        options = {o.label: o for o in copy.question_options.all()}
        self.assertEqual(list(options), ["Yes", "No"])
        self.assertEqual(copy.review_answer_value, [options["Yes"].uuid.hex])
        # Conditions on the original are not copied onto the copy.
        self.assertFalse(copy.dependent_questions.exists())
        # The original detail question and its copy.
        self.assertEqual(self.select.dependent_questions.count(), 2)

    def test_a_section_is_copied_without_its_questions(self):
        response = self.duplicate(self.section)
        copy = models.Question.objects.get(uuid=response.data["uuid"])

        self.assertFalse(copy.section_questions.exists())
        self.assertEqual(list(self.section.section_questions.all()), [self.detail])

    def test_a_repeating_group_is_copied_with_its_questions(self):
        response = self.duplicate(self.group)
        copy = models.Question.objects.get(uuid=response.data["uuid"])

        self.assertEqual(copy.description, "Members (copy)")
        children = copy.get_children()
        # The questions of the group keep their text.
        self.assertEqual([c.description for c in children], ["Share"])
        self.assertNotEqual(children[0].pk, self.share.pk)
        self.assertEqual(
            copy.column_totals,
            [{"question": children[0].uuid.hex, "max": "100", "exact": True}],
        )
        self.assertEqual(copy.unique_columns, [children[0].uuid.hex])
        self.assertEqual(list(self.group.get_children()), [self.share])

    def test_a_question_of_a_group_is_copied_into_the_group(self):
        response = self.duplicate(self.share)
        copy = models.Question.objects.get(uuid=response.data["uuid"])

        self.assertEqual(copy.parent, self.group)
        self.assertEqual(
            [c.description for c in self.group.get_children()],
            ["Share", "Share (copy)"],
        )
        self.assertEqual(
            self.top_level(), ["Kind", "Details", "Why", "Members", "Last"]
        )

    def test_a_long_text_is_cut_to_fit_the_mark(self):
        limit = cast(Any, models.Question._meta.get_field("description")).max_length
        self.select.description = "x" * limit
        self.select.save()

        response = self.duplicate(self.select)

        copy = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(len(copy.description), limit)
        self.assertTrue(copy.description.endswith("x (copy)"))
        self.select.refresh_from_db()
        self.assertEqual(self.select.description, "x" * limit)

    def test_a_question_of_a_locked_checklist_cannot_be_duplicated(self):
        with mock.patch.object(utils, "CHECKLIST_EDIT_GUARDS", [_refuse_all]):
            response = self.duplicate(self.select)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.checklist.questions.count(), 6)

    def test_owner_cannot_duplicate_a_question(self):
        response = self.duplicate(self.select, self.fixture.owner)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_answers_are_not_copied(self):
        factories.AnswerFactory(question=self.select)

        response = self.duplicate(self.select)

        copy = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertFalse(models.Answer.objects.filter(question=copy).exists())
