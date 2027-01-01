from unittest import mock

from django.contrib import admin
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.test import RequestFactory
from rest_framework.test import APITestCase

from waldur_core.checklist.enums import ChecklistTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.fixtures import CallRole
from waldur_core.permissions.tests.factories import rename_role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import ResourceTemplateSelectionModes
from waldur_mastermind.proposal.tests import factories as proposal_factories


class CallModelValidationTest(APITestCase):
    """Call.clean() on a call that is already saved."""

    def setUp(self):
        self.call = proposal_factories.CallFactory()
        # A fresh instance, so the tracker compares against what is stored.
        self.call = models.Call.objects.get(pk=self.call.pk)

    def add_proposal(self):
        proposal_factories.ProposalFactory(
            round=proposal_factories.RoundFactory(call=self.call)
        )

    def new_checklist(self):
        return checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROPOSAL_COMPLIANCE
        )

    def test_saved_call_without_proposals_validates(self):
        self.call.full_clean()

    def test_switching_saved_call_to_single_selection_validates(self):
        self.call.resource_template_selection_mode = (
            ResourceTemplateSelectionModes.SINGLE
        )
        self.call.full_clean()

    def test_saved_call_with_proposals_validates_when_nothing_locked_changed(self):
        self.add_proposal()
        self.call.name = "Renamed"
        self.call.full_clean()

    def test_checklist_change_refused_when_proposals_exist(self):
        self.add_proposal()
        self.call.compliance_checklist = self.new_checklist()

        with self.assertRaisesMessage(
            ValidationError, "Cannot change compliance checklist when proposals exist"
        ):
            self.call.clean()

    def test_checklist_change_allowed_without_proposals(self):
        self.call.compliance_checklist = self.new_checklist()
        self.call.clean()

    def test_slug_template_change_refused_when_proposals_exist(self):
        self.add_proposal()
        self.call.proposal_slug_template = "{call_slug}-{counter_padded}"

        with self.assertRaisesMessage(
            ValidationError, "Cannot change proposal slug template when proposals exist"
        ):
            self.call.clean()

    def test_slug_template_change_allowed_without_proposals(self):
        self.call.proposal_slug_template = "{call_slug}-{counter_padded}"
        self.call.clean()

    def test_blank_and_missing_slug_template_are_the_same(self):
        self.add_proposal()
        for stored, new in ((None, ""), ("", None)):
            with self.subTest(stored=stored, new=new):
                self.call.proposal_slug_template = stored
                self.call.save()
                self.call = models.Call.objects.get(pk=self.call.pk)
                self.call.proposal_slug_template = new
                self.call.clean()

    def test_deactivated_panel_chair_does_not_block_other_changes(self):
        chair = structure_factories.UserFactory()
        self.call.add_user(chair, CallRole.PANEL_MEMBER)
        self.call.panel_chair = chair
        self.call.save()
        chair.is_active = False
        chair.save()
        self.call = models.Call.objects.get(pk=self.call.pk)

        self.call.name = "Renamed"
        self.call.clean()

    def test_deactivated_user_is_refused_as_a_new_panel_chair(self):
        chair = structure_factories.UserFactory()
        self.call.add_user(chair, CallRole.PANEL_MEMBER)
        chair.is_active = False
        chair.save()
        self.call.panel_chair = chair

        with self.assertRaises(ValidationError) as caught:
            self.call.clean()

        self.assertEqual(
            caught.exception.message_dict["panel_chair"],
            ["Panel chair's account is deactivated."],
        )

    def test_panel_chair_without_the_panel_member_role_is_refused(self):
        self.call.panel_chair = structure_factories.UserFactory()

        with self.assertRaises(ValidationError) as caught:
            self.call.clean()

        self.assertEqual(
            caught.exception.message_dict["panel_chair"],
            ["Panel chair must hold the panel member role on this call."],
        )

    def test_panel_seat_refusal_names_the_renamed_role(self):
        rename_role(CallRole.PANEL_MEMBER, "Committee member")
        self.call.panel_vice_chair = structure_factories.UserFactory()

        with self.assertRaises(ValidationError) as caught:
            self.call.clean()

        self.assertEqual(
            caught.exception.message_dict["panel_vice_chair"],
            ["Panel vice-chair must hold the Committee member role on this call."],
        )


class CallAdminFormTest(APITestCase):
    def setUp(self):
        self.call = proposal_factories.CallFactory()
        proposal_factories.ProposalFactory(
            round=proposal_factories.RoundFactory(call=self.call)
        )

    def form(self, **changes):
        # The admin form validates the whole model, Call.clean() included.
        call = models.Call.objects.get(pk=self.call.pk)
        request = RequestFactory().get("/")
        request.user = structure_factories.UserFactory(is_staff=True, is_superuser=True)
        form_class = admin.site._registry[models.Call].get_form(
            request, call, change=True
        )
        initial = model_to_dict(call, fields=form_class.base_fields)
        data = {key: value for key, value in initial.items() if value is not None}
        return form_class(data={**data, **changes}, instance=call)

    def test_change_form_validates_saved_call(self):
        form = self.form()

        self.assertTrue(form.is_valid(), form.errors)

    def test_change_form_shows_a_refused_change_as_a_form_error(self):
        form = self.form(allowed_duration_months="[3]", fixed_duration_in_days=30)

        self.assertFalse(form.is_valid())
        self.assertIn("allowed_duration_months", form.errors)

    def test_change_form_shows_an_error_on_a_hidden_field(self):
        form = self.form(name="Renamed")
        refusal = ValidationError({"panel_vice_chair": "Refused."})

        with mock.patch.object(models.Call, "clean", side_effect=refusal):
            self.assertFalse(form.is_valid())

        self.assertIn("Panel vice chair: Refused.", form.non_field_errors())

    def test_change_form_saves_a_call_whose_chairs_are_one_person(self):
        chair = structure_factories.UserFactory()
        self.call.add_user(chair, CallRole.PANEL_MEMBER)
        models.Call.objects.filter(pk=self.call.pk).update(
            panel_chair=chair, panel_vice_chair=chair
        )

        form = self.form(name="Renamed")

        self.assertTrue(form.is_valid(), form.errors)

    def test_change_form_saves_a_call_naming_a_removed_role(self):
        models.Call.objects.filter(pk=self.call.pk).update(
            applicant_cc_roles=["No such role"]
        )

        form = self.form(name="Renamed")

        self.assertTrue(form.is_valid(), form.errors)

    def test_change_form_saves_a_call_whose_panel_chair_is_deactivated(self):
        chair = structure_factories.UserFactory()
        self.call.add_user(chair, CallRole.PANEL_MEMBER)
        self.call.panel_chair = chair
        self.call.save()
        chair.is_active = False
        chair.save()

        form = self.form(name="Renamed")

        self.assertTrue(form.is_valid(), form.errors)
