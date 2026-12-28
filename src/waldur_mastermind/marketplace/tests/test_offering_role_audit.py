from rest_framework import test

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.tests import factories


class OfferingRoleAuditTest(test.APITestCase):
    """A role a provider defines for its offering has a history as well."""

    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.owner = self.fixture.owner
        self.client.force_authenticate(self.owner)

    def get_event(self, event_type):
        event = Event.objects.get(event_type=event_type)
        self.assertEqual(event.context["role_uuid"], self.role_uuid)
        self.assertIn(self.owner.username, event.context["initiated_by"])
        return event

    def test_create_update_and_delete_are_recorded(self):
        url = "/api/marketplace-offering-roles/"
        response = self.client.post(
            url,
            {
                "name": "operator",
                "content_type_input": "resource",
                "offering": self.offering.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.role_uuid = response.data["uuid"]
        self.get_event(EventType.ROLE_DEFINITION_CREATED)

        response = self.client.patch(f"{url}{self.role_uuid}/", {"name": "admin"})
        self.assertEqual(response.status_code, 200, response.data)
        event = self.get_event(EventType.ROLE_DEFINITION_UPDATED)
        self.assertEqual(event.context["old_name"], "operator")

        response = self.client.delete(f"{url}{self.role_uuid}/")
        self.assertEqual(response.status_code, 204)
        self.get_event(EventType.ROLE_DEFINITION_DELETED)
