"""A call starts an application form of its own: a copy of a template or of
another call's form, or a blank one (waldur-mastermind#1587)."""

from unittest import mock

from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, serializers, utils
from waldur_mastermind.proposal.enums import CallStates
from waldur_mastermind.proposal.tests import factories, fixtures


def compliance_form(name, organization=None):
    return checklist_factories.ChecklistFactory(
        name=name,
        checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
        organization=organization,
    )


class StartApplicationFormTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.customer = self.fixture.customer
        self.staff = self.fixture.staff
        # The fixture's own call has a proposal already.
        self.call = factories.CallFactory(
            manager=self.fixture.manager, state=CallStates.ACTIVE
        )
        self.call_manager = structure_factories.UserFactory()
        self.call.add_user(self.call_manager, CallRole.MANAGER)

        self.template = compliance_form("Portal template")
        self.section = checklist_factories.QuestionFactory(
            checklist=self.template,
            question_type=QuestionTypes.SECTION,
            description="Eligibility",
            order=1,
        )
        self.choice = checklist_factories.QuestionFactory(
            checklist=self.template,
            question_type=QuestionTypes.SINGLE_SELECT,
            description="Are you eligible?",
            section=self.section,
            order=2,
        )
        self.yes = checklist_factories.QuestionOptionFactory(
            question=self.choice, label="Yes"
        )
        self.details = checklist_factories.QuestionFactory(
            checklist=self.template, description="Tell us more", order=3
        )
        checklist_factories.QuestionDependencyFactory(
            question=self.details,
            depends_on_question=self.choice,
            required_answer_value=[str(self.yes.uuid)],
        )

        # Another call of the same organisation, managed by the same person.
        self.other_call = factories.CallFactory(manager=self.fixture.manager)
        self.other_call.add_user(self.call_manager, CallRole.MANAGER)
        self.other_form = compliance_form("Other call form", self.customer)
        checklist_factories.QuestionFactory(
            checklist=self.other_form, description="Other question"
        )
        models.CallOwnedForm.objects.create(
            call=self.other_call, checklist=self.other_form
        )
        self.other_call.compliance_checklist = self.other_form
        self.other_call.save(update_fields=["compliance_checklist"])

    def start(self, user=None, target=None, **payload):
        self.client.force_authenticate(user or self.call_manager)
        payload.setdefault("name", "Our form")
        return self.client.post(
            factories.CallFactory.get_protected_url(
                target or self.call, action="start_application_form"
            ),
            payload,
        )

    def own_form(self):
        self.call.refresh_from_db()
        form = self.call.compliance_checklist
        assert form is not None
        self.assertTrue(
            models.CallOwnedForm.objects.filter(call=self.call, checklist=form).exists()
        )
        self.assertEqual(form.organization, self.customer)
        return form

    def test_template_is_copied_with_sections_options_and_conditions(self):
        response = self.start(source="template", checklist=self.template.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.own_form()
        self.assertNotEqual(form, self.template)
        self.assertEqual(form.name, "Our form")
        self.assertEqual(form.checklist_type, ChecklistTypes.PROPOSAL_COMPLIANCE)
        questions = {q.description: q for q in form.questions.all()}
        self.assertEqual(
            set(questions), {"Eligibility", "Are you eligible?", "Tell us more"}
        )
        choice = questions["Are you eligible?"]
        self.assertEqual(choice.section, questions["Eligibility"])
        option = choice.question_options.get()
        self.assertEqual(option.label, "Yes")
        dependency = questions["Tell us more"].dependencies.get()
        self.assertEqual(dependency.depends_on_question, choice)
        self.assertEqual(dependency.required_answer_value, [str(option.uuid)])

    def test_copy_and_source_change_independently(self):
        self.start(source="template", checklist=self.template.uuid.hex)
        form = self.own_form()
        copy = form.questions.get(description="Tell us more")
        copy.description = "Changed in the copy"
        copy.save()
        self.details.refresh_from_db()
        self.assertEqual(self.details.description, "Tell us more")
        self.details.description = "Changed in the source"
        self.details.save()
        copy.refresh_from_db()
        self.assertEqual(copy.description, "Changed in the copy")

    def test_answers_are_never_copied(self):
        checklist_factories.AnswerFactory(question=self.details)
        self.start(source="template", checklist=self.template.uuid.hex)
        form = self.own_form()
        self.assertFalse(
            checklist_models.Answer.objects.filter(question__checklist=form).exists()
        )

    def test_call_manager_edits_the_copy_right_away(self):
        self.start(source="template", checklist=self.template.uuid.hex)
        form = self.own_form()
        response = self.client.get(
            checklist_factories.ChecklistFactory.get_admin_url(form)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["can_edit"])

    def test_another_calls_form_is_copied(self):
        response = self.start(source="call", call=self.other_call.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.own_form()
        self.assertNotEqual(form, self.other_form)
        self.assertEqual(
            list(form.questions.values_list("description", flat=True)),
            ["Other question"],
        )
        # The source call keeps its own form.
        self.other_call.refresh_from_db()
        self.assertEqual(self.other_call.compliance_checklist, self.other_form)

    def test_blank_form(self):
        response = self.start(source="blank", name="Blank form")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.own_form()
        self.assertEqual(form.name, "Blank form")
        self.assertFalse(form.questions.exists())

    def test_form_of_a_call_the_user_may_not_update_is_refused(self):
        stranger_call = factories.CallFactory(manager=self.fixture.manager)
        stranger_call.compliance_checklist = compliance_form("Theirs", self.customer)
        stranger_call.save(update_fields=["compliance_checklist"])
        response = self.start(source="call", call=stranger_call.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("call", response.data)
        # Staff may copy it.
        response = self.start(self.staff, source="call", call=stranger_call.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_form_of_another_organization_is_refused(self):
        foreign = compliance_form("Foreign", structure_factories.CustomerFactory())
        for user in (self.call_manager, self.staff):
            response = self.start(user, source="template", checklist=foreign.uuid.hex)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("checklist", response.data)

    def test_another_calls_own_form_is_refused_as_template(self):
        response = self.start(source="template", checklist=self.other_form.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another call", str(response.data["checklist"]))

    def test_the_current_form_is_copied_even_when_another_call_owns_it(self):
        # A call duplicated before calls owned forms shares its source's form.
        self.call.compliance_checklist = self.other_form
        self.call.save(update_fields=["compliance_checklist"])
        response = self.start(
            source="template", checklist=self.other_form.uuid.hex, replace=True
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        form = self.own_form()
        self.assertNotEqual(form, self.other_form)
        # Only detached: the other call still owns and uses it.
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=self.other_form.pk).exists()
        )

    def test_call_with_proposals_is_refused(self):
        call = self.fixture.call
        call.add_user(self.call_manager, CallRole.MANAGER)
        self.assertTrue(call.has_proposals())
        before = call.compliance_checklist_id
        response = self.start(target=call, source="blank", replace=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("proposals", str(response.data))
        call.refresh_from_db()
        self.assertEqual(call.compliance_checklist_id, before)

    def test_replacing_needs_confirmation(self):
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        response = self.start(source="blank")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("replace", response.data)

    def test_replacing_a_shared_form_only_detaches_it(self):
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        response = self.start(source="blank", replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=self.template.pk).exists()
        )

    def test_replacing_an_own_form_deletes_it(self):
        self.start(source="blank", name="First")
        first = self.own_form()
        response = self.start(source="blank", name="Second", replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.own_form().name, "Second")
        self.assertFalse(
            checklist_models.Checklist.objects.filter(pk=first.pk).exists()
        )

    def test_own_form_used_by_a_step_is_kept(self):
        self.start(source="blank", name="First")
        first = self.own_form()
        step = self.call.workflow_steps.first()
        assert step is not None
        step.checklist = first
        step.save(update_fields=["checklist"])
        self.start(source="blank", name="Second", replace=True)
        self.assertTrue(checklist_models.Checklist.objects.filter(pk=first.pk).exists())

    def test_shared_forms_stay_until_someone_copies(self):
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(factories.CallFactory.get_protected_url(self.call))
        self.assertTrue(response.data["compliance_checklist_shared"])
        self.call.refresh_from_db()
        self.assertEqual(self.call.compliance_checklist, self.template)

    def test_a_form_changed_meanwhile_is_not_replaced(self):
        validate = serializers.StartApplicationFormSerializer.validate

        def validate_then_race(serializer, attrs):
            attrs = validate(serializer, attrs)
            # Another tab gives the call a form once this request is checked.
            utils.start_application_form(self.call, None, "Other tab", None)
            return attrs

        with mock.patch.object(
            serializers.StartApplicationFormSerializer,
            "validate",
            validate_then_race,
        ):
            response = self.start(source="blank", name="This tab")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("changed meanwhile", str(response.data["replacing"]))
        self.assertEqual(self.own_form().name, "Other tab")

    # The form the user agreed to replace (waldur-mastermind#1666)

    def test_stale_replacing_is_refused_and_changes_nothing(self):
        self.start(source="blank", name="Seen")
        seen = self.own_form()
        # Another tab replaced it meanwhile.
        self.start(source="blank", name="Set meanwhile", replace=True)
        current = self.own_form()
        response = self.start(
            source="blank", name="This tab", replace=True, replacing=seen.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("changed meanwhile", str(response.data["replacing"]))
        self.assertEqual(self.own_form(), current)

    def test_matching_replacing_replaces(self):
        self.start(source="blank", name="Seen")
        seen = self.own_form()
        response = self.start(
            source="blank", name="Next", replace=True, replacing=seen.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.own_form().name, "Next")
        self.assertFalse(checklist_models.Checklist.objects.filter(pk=seen.pk).exists())

    def test_null_replacing_is_refused_once_the_call_has_a_form(self):
        self.start(source="blank", name="Set meanwhile")
        current = self.own_form()
        response = self.start(
            source="blank", name="This tab", replace=True, replacing=None
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("changed meanwhile", str(response.data["replacing"]))
        self.assertEqual(self.own_form(), current)

    def test_null_replacing_starts_the_first_form(self):
        response = self.start(source="blank", replacing=None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.own_form()

    def test_a_name_another_usable_form_has_gets_the_call_name(self):
        # Making an own copy of the shared form the call uses keeps its name.
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        response = self.start(
            source="template",
            checklist=self.template.uuid.hex,
            name="Portal template",
            replace=True,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        copy = self.own_form()
        self.assertEqual(copy.name, f"Portal template ({self.call.name})")

        # The form being replaced does not hold its name against the new one.
        response = self.start(source="blank", name=copy.name, replace=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.own_form().name, copy.name)

    def test_user_without_call_update_is_refused(self):
        outsider = structure_factories.UserFactory()
        response = self.start(outsider, source="blank")
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_archived_call_is_refused(self):
        models.Call.objects.filter(pk=self.call.pk).update(state=CallStates.ARCHIVED)
        response = self.start(source="blank")
        self.assertIn(
            response.status_code,
            (status.HTTP_400_BAD_REQUEST, status.HTTP_409_CONFLICT),
        )
