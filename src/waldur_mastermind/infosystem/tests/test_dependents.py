from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.infosystem import enums, models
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

    def summaries(self, change, obj, user=None):
        user = user or structure_factories.UserFactory(is_staff=True)
        return [d.summary for d in marketplace_dependents.dependents(change, obj, user)]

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
    """What the provider learns, before archiving a plan, about the
    organizations whose planned components intend to order it: the names of
    the infosystems it may see, and only how many other organizations have
    any (#1268)."""

    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.offering = marketplace_factories.OfferingFactory(shared=True)
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.provider_owner = structure_factories.UserFactory()
        self.offering.customer.add_user(self.provider_owner, CustomerRole.OWNER)

        for index, name in enumerate(
            ("Undisclosed tax fraud register", "Another register")
        ):
            consumer = structure_factories.CustomerFactory(name=f"Tax Board {index}")
            project = structure_factories.ProjectFactory(
                customer=consumer, name="Secret project"
            )
            infosystem = factories.InfosystemFactory(
                customer=consumer,
                project=project,
                name=name,
                description="Not public yet",
            )
            factories.ComponentFactory(
                infosystem=infosystem,
                name="fraud-db",
                kind=enums.ComponentKinds.PLANNED,
                intended_plan=self.plan,
            )
            # Two of one organization count once.
            factories.ComponentFactory(
                infosystem=factories.InfosystemFactory(customer=consumer),
                kind=enums.ComponentKinds.PLANNED,
                intended_plan=self.plan,
            )

    def get(self, user):
        self.client.force_authenticate(user)
        return self.client.get(
            marketplace_factories.OfferingFactory.get_url(self.offering, "dependents"),
            {"change": "plan_archived", "plan_uuid": self.plan.uuid.hex},
        )

    def test_provider_learns_only_how_many_organizations(self):
        response = self.get(self.provider_owner)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "summary": "Infosystems in 2 other organizations plan to order it.",
                    "blocks": False,
                    "blocks_staff": False,
                }
            ],
        )

    def test_provider_names_its_own_organizations_infosystems(self):
        own = factories.InfosystemFactory(
            customer=self.offering.customer, name="Own portal"
        )
        factories.ComponentFactory(
            infosystem=own,
            kind=enums.ComponentKinds.PLANNED,
            intended_plan=self.plan,
        )
        response = self.get(self.provider_owner)
        self.assertEqual(
            response.data[0]["summary"],
            "Infosystems plan to order it: Own portal. "
            "Infosystems in 2 other organizations plan to order it.",
        )

    def test_one_other_organization(self):
        models.Infosystem.objects.filter(customer__name="Tax Board 1").delete()
        response = self.get(self.provider_owner)
        self.assertEqual(
            response.data[0]["summary"],
            "Infosystems in 1 other organization plan to order it.",
        )

    def test_staff_and_support_learn_the_names(self):
        staff = structure_factories.UserFactory(is_staff=True)
        support = structure_factories.UserFactory(is_support=True)
        found = [
            marketplace_dependents.dependents(Changes.PLAN_ARCHIVED, self.plan, user)
            for user in (staff, support)
        ]
        for (dependent,) in found:
            self.assertIn("Undisclosed tax fraud register", dependent.summary)
            self.assertIn("Another register", dependent.summary)
            for hidden in ("Tax Board", "Secret project", "fraud-db", "Not public"):
                self.assertNotIn(hidden, dependent.summary)

    def test_nothing_is_named_without_a_user(self):
        (dependent,) = marketplace_dependents.dependents(
            Changes.PLAN_ARCHIVED, self.plan, None
        )
        self.assertEqual(
            dependent.summary,
            "Infosystems in 2 other organizations plan to order it.",
        )

    def test_someone_outside_the_provider_learns_nothing(self):
        response = self.get(structure_factories.UserFactory())
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
