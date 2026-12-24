"""Form templates: application and step forms no call owns, which a call's
forms start from. Whoever may create calls in an organisation makes, edits,
copies and deletes its templates through the checklist administration, and
reads the portal's to start from."""

from datetime import timedelta
from typing import Any, cast

from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.configuration.testing import override_config
from waldur_core.core.models import PersonalAccessToken
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.tests import factories, fixtures

CHECKLISTS_URL = checklist_factories.ChecklistFactory.get_admin_list_url()
QUESTIONS_URL = checklist_factories.QuestionFactory.get_admin_list_url()


def checklist_url(checklist, action=None):
    url = checklist_factories.ChecklistFactory.get_admin_url(checklist)
    return url if action is None else url + action + "/"


def customer_uuid(customer):
    return customer.uuid.hex


class FormTemplatesTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.customer = self.fixture.customer
        self.call = self.fixture.call
        self.organizer = self.fixture.call_organizer_user
        self.call_manager = self.fixture.call_manager

        self.template = self.form("Organisation template", self.customer)
        self.step_template = self.form(
            "Organisation step template",
            self.customer,
            ChecklistTypes.WORKFLOW_STEP,
        )
        self.portal_template = self.form("Portal template", None)
        self.other_customer = structure_factories.CustomerFactory()
        factories.CallManagingOrganisationFactory(customer=self.other_customer)
        self.other_template = self.form("Other template", self.other_customer)
        self.metadata = self.form(
            "Metadata", self.customer, ChecklistTypes.PROJECT_METADATA
        )
        self.own_form = self.form("Own form", self.customer)
        models.CallOwnedForm.objects.create(call=self.call, checklist=self.own_form)

    def form(self, name, organization, checklist_type=None):
        return checklist_factories.ChecklistFactory(
            name=name,
            checklist_type=checklist_type or ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=organization,
        )

    def templates(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(CHECKLISTS_URL, {"is_form_template": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {item["name"]: item for item in response.data}

    def create(self, user, organization, checklist_type=None):
        self.client.force_authenticate(user)
        return self.client.post(
            CHECKLISTS_URL,
            {
                "name": "New template",
                "checklist_type": checklist_type or ChecklistTypes.PROPOSAL_COMPLIANCE,
                "customer": organization and customer_uuid(organization),
            },
            format="json",
        )

    def test_organizer_lists_their_organisations_and_the_portals_templates(self):
        templates = self.templates(self.organizer)
        self.assertEqual(
            set(templates),
            {"Organisation template", "Organisation step template", "Portal template"},
        )
        self.assertTrue(templates["Organisation template"]["can_edit"])
        self.assertFalse(templates["Portal template"]["can_edit"])

    def test_staff_list_every_template(self):
        self.assertEqual(
            set(self.templates(self.fixture.staff)),
            {
                "Organisation template",
                "Organisation step template",
                "Portal template",
                "Other template",
            },
        )

    def test_an_archived_calls_own_form_is_not_a_template(self):
        self.call.state = "archived"
        self.call.save(update_fields=["state"])
        self.assertNotIn("Own form", self.templates(self.fixture.staff))

    def test_call_manager_only_reads_the_templates_they_start_from(self):
        templates = self.templates(self.call_manager)
        self.assertEqual(
            set(templates),
            {"Organisation template", "Organisation step template", "Portal template"},
        )
        self.assertFalse(any(item["can_edit"] for item in templates.values()))
        response = self.client.get(checklist_url(self.template, "questions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        refused = (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND)
        for template in (self.template, self.portal_template):
            for response in (
                self.client.patch(checklist_url(template), {"name": "Renamed"}),
                self.client.delete(checklist_url(template)),
                self.client.post(checklist_url(template, "duplicate")),
            ):
                self.assertIn(response.status_code, refused)
        response = self.client.get(checklist_url(self.other_template))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.create(self.call_manager, self.customer)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_whoever_configures_no_call_reads_no_template(self):
        for user in (self.fixture.reviewer_1, structure_factories.UserFactory()):
            self.client.force_authenticate(user)
            response = self.client.get(CHECKLISTS_URL, {"is_form_template": True})
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_organizer_makes_templates_of_their_organisation(self):
        for checklist_type in (
            ChecklistTypes.PROPOSAL_COMPLIANCE,
            ChecklistTypes.WORKFLOW_STEP,
        ):
            response = self.create(self.organizer, self.customer, checklist_type)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
            template = checklist_models.Checklist.objects.get(
                uuid=response.data["uuid"]
            )
            self.assertEqual(template.organization, self.customer)
            self.assertEqual(template.checklist_type, checklist_type)

    def test_organizer_makes_no_other_checklist(self):
        before = checklist_models.Checklist.objects.count()
        for response in (
            self.create(self.organizer, self.other_customer),
            self.create(self.organizer, None),
            self.create(self.organizer, self.customer, ChecklistTypes.PROJECT_METADATA),
            self.create(self.call_manager, self.customer),
            self.create(self.fixture.owner, self.customer),
        ):
            self.assertEqual(
                response.status_code, status.HTTP_403_FORBIDDEN, response.data
            )
        self.assertEqual(checklist_models.Checklist.objects.count(), before)

    def test_organizer_edits_their_template_and_its_questions(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.patch(checklist_url(self.template), {"name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.post(
            QUESTIONS_URL,
            {
                "checklist": checklist_url(self.template),
                "description": "Why?",
                "question_type": QuestionTypes.TEXT_INPUT,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(self.template.questions.count(), 1)

    def test_organizer_only_reads_the_portals_templates(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.get(checklist_url(self.portal_template))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(
            checklist_url(self.portal_template), {"name": "Renamed"}
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.delete(checklist_url(self.portal_template))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_organizer_reaches_no_other_organisations_template(self):
        self.client.force_authenticate(self.organizer)
        for response in (
            self.client.get(checklist_url(self.other_template)),
            self.client.patch(checklist_url(self.other_template), {"name": "X"}),
            self.client.delete(checklist_url(self.other_template)),
            self.client.post(checklist_url(self.other_template, "duplicate")),
        ):
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_organizer_deletes_their_unused_template(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.delete(checklist_url(self.template))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            checklist_models.Checklist.objects.filter(pk=self.template.pk).exists()
        )

    def test_a_template_a_call_uses_itself_is_read_only(self):
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        factories.CallWorkflowStepFactory(call=self.call, checklist=self.step_template)
        for template in (self.template, self.step_template):
            self.assertFalse(self.templates(self.organizer)[template.name]["can_edit"])
            response = self.client.patch(checklist_url(template), {"name": "Renamed"})
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            response = self.client.delete(checklist_url(template))
            # With every template in use there is none they may delete.
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )
            response = self.client.post(checklist_url(template, "duplicate"))
            self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_staff_do_not_delete_a_template_a_call_uses(self):
        self.call.compliance_checklist = self.template
        self.call.save(update_fields=["compliance_checklist"])
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.delete(checklist_url(self.template))
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=self.template.pk).exists()
        )

    def test_organizer_does_not_move_a_template_out_of_their_organisation(self):
        self.client.force_authenticate(self.organizer)
        for change in (
            {"customer": None},
            {"checklist_type": ChecklistTypes.PROJECT_METADATA},
        ):
            response = self.client.patch(
                checklist_url(self.template), change, format="json"
            )
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_calls_own_form_is_not_deleted_here(self):
        for user in (self.organizer, self.call_manager):
            self.client.force_authenticate(user)
            response = self.client.delete(checklist_url(self.own_form))
            # The call manager may delete no checklist at all.
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )
        self.assertTrue(
            checklist_models.Checklist.objects.filter(pk=self.own_form.pk).exists()
        )

    def test_organizer_copies_the_portals_template_into_their_organisation(self):
        checklist_factories.QuestionFactory(checklist=self.portal_template)
        self.client.force_authenticate(self.organizer)
        response = self.client.post(
            checklist_url(self.portal_template, "duplicate"),
            {"customer": customer_uuid(self.customer), "name": "Ours"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = checklist_models.Checklist.objects.get(uuid=response.data["uuid"])
        self.assertEqual(copy.name, "Ours")
        self.assertEqual(copy.organization, self.customer)
        self.assertEqual(copy.questions.count(), 1)

    def test_organizer_does_not_copy_the_portals_template_for_the_portal(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.post(checklist_url(self.portal_template, "duplicate"))
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_organizer_saves_a_calls_form_as_a_template(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.post(
            checklist_url(self.own_form, "duplicate"),
            {"customer": customer_uuid(self.customer), "name": "From the call"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = checklist_models.Checklist.objects.get(uuid=response.data["uuid"])
        self.assertFalse(models.CallOwnedForm.objects.filter(checklist=copy).exists())
        self.assertIn("From the call", self.templates(self.organizer))

    def test_call_manager_does_not_save_a_calls_form_as_a_template(self):
        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            checklist_url(self.own_form, "duplicate"),
            {"customer": customer_uuid(self.customer)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_copy_keeps_the_original_organisation(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(checklist_url(self.other_template, "duplicate"))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        copy = checklist_models.Checklist.objects.get(uuid=response.data["uuid"])
        self.assertEqual(copy.organization, self.other_customer)
        self.assertEqual(copy.name, "Other template (copy)")

    def copy(self, template, **body):
        return self.client.post(
            checklist_url(template, "duplicate"),
            {"customer": customer_uuid(self.customer), **body},
            format="json",
        )

    def test_a_name_in_use_gets_the_organisations_name(self):
        self.client.force_authenticate(self.organizer)
        response = self.copy(self.portal_template, name="Portal template")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["name"], f"Portal template ({self.customer.name})"
        )
        response = self.copy(self.portal_template, name="Portal template")
        self.assertEqual(
            response.data["name"], f"Portal template ({self.customer.name}, 2)"
        )
        self.create(self.organizer, self.customer)
        response = self.create(self.organizer, self.customer)
        self.assertEqual(response.data["name"], f"New template ({self.customer.name})")
        # Another organisation's template is not met here, and does not count.
        response = self.copy(self.portal_template, name="Other template")
        self.assertEqual(response.data["name"], "Other template")

    def test_repeated_copies_are_numbered(self):
        self.client.force_authenticate(self.organizer)
        names = [self.copy(self.template).data["name"] for _ in range(3)]
        self.assertEqual(
            names,
            [
                "Organisation template (copy)",
                "Organisation template (copy, 2)",
                "Organisation template (copy, 3)",
            ],
        )

    def test_a_long_name_in_use_is_shortened(self):
        limit = cast(Any, checklist_models.Checklist._meta.get_field("name")).max_length
        template = self.form("x" * limit, None)
        self.client.force_authenticate(self.organizer)
        response = self.copy(template, name=template.name)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertLessEqual(len(response.data["name"]), limit)
        self.assertTrue(response.data["name"].endswith(")"))

    def test_a_template_is_not_renamed_to_a_name_in_use(self):
        self.client.force_authenticate(self.organizer)
        url = checklist_url(self.template)
        for name in ("Portal template", "Organisation step template"):
            response = self.client.patch(url, {"name": name})
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("name", response.data)
        for name in ("Organisation template", "Other template"):
            response = self.client.patch(url, {"name": name})
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_calls_own_form_is_still_renamed_freely(self):
        self.client.force_authenticate(self.organizer)
        response = self.client.patch(
            checklist_url(self.own_form), {"name": "Portal template"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_only_staff_copy_a_form_that_depends_on_another_form(self):
        question = checklist_factories.QuestionFactory(checklist=self.portal_template)
        elsewhere = checklist_factories.QuestionFactory(checklist=self.other_template)
        dependency = checklist_models.QuestionDependency.objects.create(
            question=question,
            depends_on_question=elsewhere,
            operator="not_empty",
            required_answer_value=[],
        )
        self.client.force_authenticate(self.organizer)
        response = self.copy(self.portal_template)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.fixture.staff)
        response = self.copy(self.portal_template)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        # One within the form is copied with it.
        dependency.depends_on_question = checklist_factories.QuestionFactory(
            checklist=self.portal_template
        )
        dependency.save()
        self.client.force_authenticate(self.organizer)
        response = self.copy(self.portal_template)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        question.required_when_question = elsewhere
        question.save(update_fields=["required_when_question"])
        response = self.copy(self.portal_template)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class DeletedCallFormsTest(test.APITestCase):
    """A deleted call's own forms do not turn into templates."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.organizer = self.fixture.call_organizer_user
        self.call = factories.CallFactory(
            manager=self.fixture.manager, state=models.CallStates.DRAFT
        )
        self.form = self.own_form("Application", ChecklistTypes.PROPOSAL_COMPLIANCE)
        self.step_form = self.own_form("Review", ChecklistTypes.WORKFLOW_STEP)
        self.call.compliance_checklist = self.form
        self.call.save(update_fields=["compliance_checklist"])
        step = self.call.workflow_steps.first()
        assert step is not None
        step.checklist = self.step_form
        step.save(update_fields=["checklist"])

    def own_form(self, name, checklist_type):
        form = checklist_factories.ChecklistFactory(
            name=name,
            checklist_type=checklist_type,
            organization=self.fixture.customer,
        )
        models.CallOwnedForm.objects.create(call=self.call, checklist=form)
        return form

    def delete_call(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.delete(
            factories.CallFactory.get_protected_url(self.call)
        )
        self.assertEqual(
            response.status_code, status.HTTP_204_NO_CONTENT, response.data
        )

    def left(self):
        return set(
            checklist_models.Checklist.objects.filter(
                pk__in=[self.form.pk, self.step_form.pk]
            )
        )

    def test_they_are_deleted_with_the_call(self):
        self.delete_call()
        self.assertEqual(self.left(), set())

    def test_one_another_call_uses_stays(self):
        other = self.fixture.call
        other.compliance_checklist = self.form
        other.save(update_fields=["compliance_checklist"])
        self.delete_call()
        self.assertEqual(self.left(), {self.form})

    def test_one_with_answers_stays(self):
        question = checklist_factories.QuestionFactory(checklist=self.step_form)
        checklist_models.Answer.objects.create(
            completion=checklist_models.ChecklistCompletion.objects.create(
                checklist=self.step_form, scope=self.fixture.proposal
            ),
            question=question,
            user=self.organizer,
            answer_data="Yes",
        )
        self.delete_call()
        self.assertEqual(self.left(), {self.step_form})

    def test_a_shared_form_stays(self):
        models.CallOwnedForm.objects.filter(checklist=self.form).delete()
        self.delete_call()
        self.assertEqual(self.left(), {self.form})


@override_config(PAT_ENABLED=True)
class FormTemplateTokenTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.organizer = self.fixture.call_organizer_user
        self.template = checklist_factories.ChecklistFactory(
            name="Organisation template",
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE,
            organization=self.fixture.customer,
        )

    def token(self, scopes):
        self.organizer.can_use_personal_access_tokens = True
        self.organizer.save(update_fields=["can_use_personal_access_tokens"])
        expires_at = timezone.now() + timedelta(days=30)
        full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
        PersonalAccessToken.objects.create(
            user=self.organizer,
            name="templates",
            token_prefix=prefix,
            token_hash=token_hash,
            scopes=scopes,
            expires_at=expires_at,
        )
        return f"Bearer {full_token}"

    def create(self):
        return self.client.post(
            CHECKLISTS_URL,
            {
                "name": "New template",
                "checklist_type": ChecklistTypes.PROPOSAL_COMPLIANCE,
                "customer": customer_uuid(self.fixture.customer),
            },
            format="json",
        )

    def test_token_keeps_templates_only_with_the_call_create_scope(self):
        self.client.credentials(
            HTTP_AUTHORIZATION=self.token([PermissionEnum.UPDATE_CALL.value])
        )
        self.assertEqual(self.create().status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.patch(checklist_url(self.template), {"name": "Renamed"})
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

        self.client.credentials(
            HTTP_AUTHORIZATION=self.token([PermissionEnum.CREATE_CALL.value])
        )
        response = self.create()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
