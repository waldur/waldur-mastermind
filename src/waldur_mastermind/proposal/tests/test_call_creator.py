from ddt import data, ddt
from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal.tests import factories, fixtures


@ddt
class CallCreatorTest(test.APITestCase):
    @data("patch", "put")
    def test_update_does_not_change_the_creator(self, method):
        fixture = fixtures.ProposalFixture()
        call = fixture.call
        creator = call.created_by
        self.client.force_authenticate(fixture.staff)

        response = getattr(self.client, method)(
            factories.CallFactory.get_protected_url(call),
            {
                "name": "Renamed call",
                "manager": factories.CallManagingOrganisationFactory.get_url(
                    call.manager
                ),
                "created_by": structure_factories.UserFactory.get_url(),
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        call.refresh_from_db()
        self.assertEqual(call.name, "Renamed call")
        self.assertEqual(call.created_by, creator)
