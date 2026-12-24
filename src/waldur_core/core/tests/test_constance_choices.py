from typing import Any

from django import forms
from django.conf import settings
from django.test import SimpleTestCase, TestCase
from rest_framework import status, test

from waldur_core.configuration.forms import SettingsForm
from waldur_core.structure.tests.factories import UserFactory


class ConstanceDefaultsTest(SimpleTestCase):
    def test_every_default_is_one_of_the_choices(self):
        for key, choices in settings.CONSTANCE_CONFIG_CHOICES.items():
            default = settings.CONSTANCE_CONFIG[key][0]
            values = default if isinstance(default, list | tuple) else [default]
            with self.subTest(key=key):
                self.assertLessEqual(set(values), {value for value, _ in choices})

    def test_every_choice_is_a_plain_value(self):
        # A choice field returns the key as it is listed here, and the settings
        # API takes an enum member, which has a ``name``, for an uploaded file.
        for key, choices in settings.CONSTANCE_CONFIG_CHOICES.items():
            with self.subTest(key=key):
                self.assertEqual({type(value) for value, _ in choices}, {str})


class ConstanceAdminFormChoicesTest(TestCase):
    """Verify admin form injects CONSTANCE_CONFIG_CHOICES into dropdown fields."""

    def setUp(self):
        self.form = SettingsForm(initial={})

    def test_choice_field_has_configured_choices(self):
        field: Any = self.form.fields["LOGIN_PAGE_LAYOUT"]
        self.assertIsInstance(field, forms.ChoiceField)
        self.assertNotIsInstance(field, forms.MultipleChoiceField)
        values = [value for value, _ in field.choices]
        self.assertIn("split-screen", values)
        self.assertIn("centered-card", values)

    def test_choice_field_validates_against_choices(self):
        field: Any = self.form.fields["LOGIN_PAGE_LAYOUT"]
        self.assertEqual(field.clean("split-screen"), "split-screen")
        with self.assertRaises(forms.ValidationError):
            field.clean("not-a-valid-layout")

    def test_multiple_choice_field_becomes_multi_select(self):
        field: Any = self.form.fields["DISABLED_OFFERING_TYPES"]
        self.assertIsInstance(field, forms.MultipleChoiceField)
        values = [value for value, _ in field.choices]
        self.assertIn("OpenStack.Tenant", values)
        self.assertIn("Marketplace.Booking", values)

    def test_multiple_choice_field_validates_against_choices(self):
        field: Any = self.form.fields["DISABLED_OFFERING_TYPES"]
        cleaned = field.clean(["OpenStack.Tenant", "Marketplace.Booking"])
        self.assertEqual(set(cleaned), {"OpenStack.Tenant", "Marketplace.Booking"})
        with self.assertRaises(forms.ValidationError):
            field.clean(["InvalidType"])

    def test_multiple_choice_field_accepts_empty(self):
        field: Any = self.form.fields["DISABLED_OFFERING_TYPES"]
        self.assertEqual(field.clean([]), [])


class ConstanceChoicesTest(test.APITestCase):
    def setUp(self):
        self.url = "/api/override-settings/"
        self.staff = UserFactory(is_staff=True)
        self.client.force_login(self.staff)

    def test_single_choice_field_validation(self):
        payload = {"DEFAULT_IDP": "eduteams"}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(self.url)
        self.assertEqual(response.data["DEFAULT_IDP"], "eduteams")

    def test_single_choice_field_invalid_value(self):
        payload = {"DEFAULT_IDP": "invalid-idp"}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("DEFAULT_IDP", response.data)

    def test_multiple_choice_field_validation(self):
        payload = {
            "DISABLED_OFFERING_TYPES": ["OpenStack.Tenant", "Marketplace.Booking"]
        }
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(self.url)
        self.assertEqual(
            set(response.data["DISABLED_OFFERING_TYPES"]),
            {"OpenStack.Tenant", "Marketplace.Booking"},
        )

    def test_multiple_choice_field_invalid_value(self):
        payload = {"DISABLED_OFFERING_TYPES": ["InvalidType"]}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("DISABLED_OFFERING_TYPES", response.data)

    def test_multiple_choice_field_empty_value(self):
        payload = {"DISABLED_OFFERING_TYPES": []}
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        response = self.client.get(self.url)
        self.assertEqual(response.data["DISABLED_OFFERING_TYPES"], [])

    def test_a_former_choice_name_is_stored_under_the_new_one(self):
        # A deployment file written before waldur/waldur-mastermind#1449.
        payload = {
            "DEFAULT_PROPOSAL_REQUIRED_FIELDS": [
                "project_summary",
                "science_sub_domain",
            ]
        }
        response = self.client.post(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.client.get(self.url)
        self.assertEqual(
            set(response.data["DEFAULT_PROPOSAL_REQUIRED_FIELDS"]),
            {"project_summary", "science_fields"},
        )
