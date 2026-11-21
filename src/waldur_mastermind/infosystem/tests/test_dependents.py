from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums
from waldur_mastermind.marketplace import dependents as marketplace_dependents
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories

Changes = marketplace_dependents.Changes


class PlannedComponentDependentsTest(test.APITestCase):
    def setUp(self):
        self.plan = marketplace_factories.PlanFactory()
        self.infosystem = factories.InfosystemFactory(name="Citizen portal")
        factories.ComponentFactory(
            infosystem=self.infosystem,
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.plan,
        )

    def summaries(self, change, obj):
        return [d.summary for d in marketplace_dependents.dependents(change, obj)]

    def test_archiving_the_plan_names_the_infosystem(self):
        (summary,) = self.summaries(Changes.PLAN_ARCHIVED, self.plan)
        self.assertIn("Citizen portal", summary)

    def test_withdrawing_the_offering_names_the_infosystem(self):
        (summary,) = self.summaries(Changes.OFFERING_WITHDRAWN, self.plan.offering)
        self.assertIn("Citizen portal", summary)

    def test_it_is_never_refused(self):
        found = marketplace_dependents.guard(
            Changes.PLAN_ARCHIVED, self.plan, structure_factories.UserFactory()
        )
        self.assertEqual(len(found), 1)

    def test_retired_infosystems_and_other_plans_are_not_named(self):
        self.infosystem.state = enums.InfosystemStates.RETIRED
        self.infosystem.save()
        self.assertEqual(self.summaries(Changes.PLAN_ARCHIVED, self.plan), [])
        other = marketplace_factories.PlanFactory()
        self.assertEqual(self.summaries(Changes.PLAN_ARCHIVED, other), [])

    def test_more_than_five_names_are_cut_short(self):
        for name in ("Bravo", "Charlie", "Delta", "Echo", "Foxtrot", "Golf"):
            factories.ComponentFactory(
                infosystem=factories.InfosystemFactory(name=name),
                kind=enums.ComponentKinds.PLANNED,
                intended_plan=self.plan,
            )
        (summary,) = self.summaries(Changes.PLAN_ARCHIVED, self.plan)
        self.assertEqual(
            summary,
            "Infosystems plan to order it: "
            "Bravo, Charlie, Citizen portal, Delta, Echo and 2 more.",
        )

    def test_names_are_given_as_text(self):
        self.infosystem.name = "<b>Ühtne</b> & 電子"
        self.infosystem.save()
        (summary,) = self.summaries(Changes.PLAN_ARCHIVED, self.plan)
        self.assertEqual(summary, "Infosystems plan to order it: <b>Ühtne</b> & 電子.")


class ProviderSeesOtherOrganizationsTest(test.APITestCase):
    """Pins what the provider learns, before archiving a plan, about the
    organizations whose planned components intend to order it. Whether it
    may learn this is a product decision; see #1268."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.offering = marketplace_factories.OfferingFactory(shared=True)
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.provider_owner = structure_factories.UserFactory()
        self.offering.customer.add_user(self.provider_owner, CustomerRole.OWNER)

        self.consumer = structure_factories.CustomerFactory(name="Tax Board")
        project = structure_factories.ProjectFactory(
            customer=self.consumer, name="Secret project"
        )
        self.draft = factories.InfosystemFactory(
            customer=self.consumer,
            project=project,
            name="Undisclosed tax fraud register",
            description="Not public yet",
        )
        factories.ComponentFactory(
            infosystem=self.draft,
            name="fraud-db",
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.plan,
        )

    def get(self, user):
        self.client.force_authenticate(user)
        return self.client.get(
            marketplace_factories.OfferingFactory.get_url(self.offering, "dependents"),
            {"change": "plan_archived", "plan_uuid": self.plan.uuid.hex},
        )

    def test_provider_learns_the_infosystem_name_only(self):
        response = self.get(self.provider_owner)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "summary": "Infosystems plan to order it: "
                    "Undisclosed tax fraud register.",
                    "blocks": False,
                    "blocks_staff": False,
                }
            ],
        )
        # Named even while a draft. The organization, project, component,
        # description and how many components are not given.
        summary = response.data[0]["summary"]
        for hidden in ("Tax Board", "Secret project", "fraud-db", "Not public yet"):
            self.assertNotIn(hidden, summary)

    def test_someone_outside_the_provider_learns_nothing(self):
        response = self.get(structure_factories.UserFactory())
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
