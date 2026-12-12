from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.onboarding.models import OnboardingQuestionMetadata
from waldur_core.structure.tests import factories as structure_factories


class CopyQuestionMetadataTest(APITestCase):
    """A copied onboarding checklist maps its answers to the same fields."""

    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA
        )
        self.email = checklist_factories.QuestionFactory(
            checklist=self.checklist, order=0, description="Email"
        )
        self.purpose = checklist_factories.QuestionFactory(
            checklist=self.checklist, order=1, description="Purpose"
        )
        self.plain = checklist_factories.QuestionFactory(
            checklist=self.checklist, order=2, description="Plain"
        )
        OnboardingQuestionMetadata.objects.create(
            question=self.email, maps_to_customer_field="email"
        )
        OnboardingQuestionMetadata.objects.create(
            question=self.purpose, intent_field="intent"
        )

    def duplicate(self, view, obj):
        url = "http://testserver" + reverse(view, kwargs={"uuid": obj.uuid.hex})
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data["uuid"]

    def test_a_copied_checklist_keeps_its_field_mappings(self):
        uuid = self.duplicate("checklists-admin-duplicate", self.checklist)

        copy = checklist_models.Checklist.objects.get(uuid=uuid)
        questions = {q.description: q for q in copy.questions.all()}
        email = OnboardingQuestionMetadata.objects.get(question=questions["Email"])
        self.assertEqual(email.maps_to_customer_field, "email")
        self.assertEqual(email.intent_field, "")
        purpose = OnboardingQuestionMetadata.objects.get(question=questions["Purpose"])
        self.assertEqual(purpose.intent_field, "intent")
        self.assertFalse(
            OnboardingQuestionMetadata.objects.filter(
                question=questions["Plain"]
            ).exists()
        )
        # The original keeps its own.
        self.assertEqual(
            OnboardingQuestionMetadata.objects.get(
                question=self.email
            ).maps_to_customer_field,
            "email",
        )

    def test_a_copied_question_starts_without_a_mapping(self):
        uuid = self.duplicate("checklists-admin-questions-duplicate", self.email)

        self.assertFalse(
            OnboardingQuestionMetadata.objects.filter(question__uuid=uuid).exists()
        )
        self.assertEqual(OnboardingQuestionMetadata.objects.count(), 2)
