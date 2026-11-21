from rest_framework import test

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
