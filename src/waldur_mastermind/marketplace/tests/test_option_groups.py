from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.common.serializers import get_option_group, order_by_option_group
from waldur_mastermind.marketplace import enums, models
from waldur_mastermind.marketplace.tests import factories


def options(**groups):
    return {
        "order": list(groups),
        "options": {
            key: {"type": "string", "label": key, **({"group": group} if group else {})}
            for key, group in groups.items()
        },
    }


class OptionGroupSaveTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        factories.ServiceProviderFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.fixture.staff)

    def create_offering(self, value):
        return self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": "offering",
                "category": factories.CategoryFactory.get_url(),
                "customer": structure_factories.CustomerFactory.get_url(
                    self.fixture.customer
                ),
                "type": enums.SUPPORT_OFFERING,
                "options": value,
            },
            format="json",
        )

    def test_groups_are_saved(self):
        response = self.create_offering(
            options(cluster="compute", rules="access", key="credentials", name=None)
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        stored = models.Offering.objects.get(uuid=response.data["uuid"]).options
        self.assertEqual(stored["options"]["cluster"]["group"], "compute")
        self.assertNotIn("group", stored["options"]["name"])

    def test_cleared_group_is_main(self):
        value = options(cluster="compute", name="compute")
        value["options"]["cluster"]["group"] = None
        value["options"]["name"]["group"] = ""

        response = self.create_offering(value)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        stored = models.Offering.objects.get(uuid=response.data["uuid"]).options
        self.assertNotIn("group", stored["options"]["cluster"])
        self.assertNotIn("group", stored["options"]["name"])

    def test_unknown_group_is_refused(self):
        response = self.create_offering(options(cluster="kubernetes"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OptionGroupOrderTest(test.APITestCase):
    def test_missing_or_unknown_group_is_main(self):
        self.assertEqual(get_option_group({}), "main")
        self.assertEqual(get_option_group({"group": "kubernetes"}), "main")
        self.assertEqual(get_option_group(None), "main")
        self.assertEqual(get_option_group({"group": "billing"}), "billing")

    def test_keys_follow_the_group_order_and_keep_their_own(self):
        value = options(
            notes="advanced",
            name=None,
            flavor="compute",
            size="compute",
            key="credentials",
        )

        self.assertEqual(
            order_by_option_group(value["options"], value["order"]),
            ["name", "flavor", "size", "key", "notes"],
        )
