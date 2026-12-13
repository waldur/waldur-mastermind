from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.structure.tests import factories as structure_factories


class AvailableChecklistsTest(APITestCase):
    def test_how_many_people_answered_is_not_shown(self):
        # Only the checklist's editors see it; anyone may call this.
        checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA
        )
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.client.get(
            "/api/onboarding-verifications/available_checklists/",
            {"checklist_type": "customer"},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        checklist = response.data["customer_checklist"]
        self.assertIn("name", checklist)
        self.assertNotIn("answered_completions_count", checklist)
        self.assertNotIn("can_edit", checklist)
