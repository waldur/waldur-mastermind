"""The hosting entity's recommended amounts, recorded in the technical
assessment.

On a per-offering assessment step that collects recommended amounts, the
offering's team records with its outcome what it recommends of each
component the proposal requests of its offering. The requested amounts
(``RequestedResource.limits``), the recommended ones and the awarded ones
(``AwardedResource.limits``) are kept and returned apart. The call team and
the offering's team read the recommendation; the applicant team only once
the step's report is released to it.
"""

from unittest import mock

from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.fixtures import CallRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import (
    call_templates,
    contributions,
    models,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ContributionOutcomes,
    ContributorSources,
    OnNegativeOutcomes,
    OutcomeSets,
    ProposalStates,
    StepContributionStatuses,
)
from waldur_mastermind.proposal.tests import factories, fixtures

RANKINGS_URL = "http://testserver" + reverse("proposal-ranking-list")


class RecommendedAmountsBase(test.APITestCase):
    """A proposal requesting two offerings, managed by different people, at
    a per-offering technical assessment collecting recommended amounts."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call_manager = self.fixture.call_manager
        self.call.reviews_visible_to_submitters = True
        self.call.save(update_fields=["reviews_visible_to_submitters"])

        models.CallWorkflowStep.objects.filter(
            call=self.call, key="administrative_check"
        ).update(is_enabled=False)
        self.call_step = models.CallWorkflowStep.objects.get(
            call=self.call, key="technical_assessment"
        )
        self.call_step.is_enabled = True
        self.call_step.contributor_source = ContributorSources.REQUESTED_OFFERING_TEAM
        self.call_step.per_requested_offering = True
        self.call_step.outcome_set = OutcomeSets.PER_OFFERING
        self.call_step.on_negative = OnNegativeOutcomes.CONTINUE
        self.call_step.applicant_visible = True
        self.call_step.collects_recommended_amounts = True
        self.call_step.checklist = None
        self.call_step.full_clean()
        self.call_step.save()

        self.proposal = factories.ProposalFactory(
            round=self.fixture.round, state=ProposalStates.SUBMITTED
        )
        self.applicant = fixtures.author_as_manager(self.proposal)
        (self.manager_a, self.requested_a, self.resource_a) = self._request_offering(
            {"node_hours": 1000, "storage": 50}
        )
        (self.manager_b, self.requested_b, self.resource_b) = self._request_offering(
            {"node_hours": 300}
        )

        workflow_service.create_step_instances(self.proposal)
        workflow_service.activate_first_step(self.proposal)
        self.proposal.refresh_from_db()
        self.instance = self.proposal.current_step

    def _request_offering(self, limits):
        """An offering billing node hours, storage and GPUs by their limit,
        of which the proposal requests ``limits``."""
        manager = structure_factories.UserFactory()
        offering = marketplace_factories.OfferingFactory()
        offering.add_user(manager, OfferingRole.MANAGER)
        plan = marketplace_factories.PlanFactory(offering=offering)
        for component_type in ("node_hours", "storage", "gpu"):
            component = marketplace_factories.OfferingComponentFactory(
                offering=offering,
                type=component_type,
                billing_type=BillingTypes.LIMIT,
            )
            marketplace_factories.PlanComponentFactory(
                plan=plan, component=component, price=1
            )
        requested = factories.RequestedOfferingFactory(
            call=self.call, offering=offering, plan=plan, created_by=self.fixture.owner
        )
        resource = factories.RequestedResourceFactory(
            proposal=self.proposal, requested_offering=requested, limits=limits
        )
        return manager, requested, resource

    def _slot(self, requested_offering):
        return self.instance.contributions.get(requested_offering=requested_offering)

    def _url(self, action):
        return factories.ProposalFactory.get_url(self.proposal, action=action)

    def _submit(self, user, contribution, recommended=None, **extra):
        self.client.force_authenticate(user)
        payload = {
            "contribution_uuid": contribution.uuid.hex,
            "outcome": ContributionOutcomes.ACCEPTED,
            **extra,
        }
        if recommended is not None:
            payload["recommended_limits"] = recommended
        return self.client.post(
            self._url("submit_contribution"), payload, format="json"
        )

    def _recommend_a(self, recommended=None):
        response = self._submit(
            self.manager_a,
            self._slot(self.requested_a),
            recommended or {"node_hours": 800, "storage": 50},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response

    def _get(self, user, action):
        self.client.force_authenticate(user)
        response = self.client.get(self._url(action))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def _by_offering(self, rows, key="requested_offering_uuid"):
        return {row[key]: row for row in rows}

    def _resources(self, user):
        return {
            row["uuid"]: row
            for row in self._get(user, "resources")
            if isinstance(row, dict)
        }


class RecordingTest(RecommendedAmountsBase):
    def test_offering_team_records_its_recommendation_with_the_outcome(self):
        response = self._recommend_a({"node_hours": 800, "storage": 50})
        slot = self._slot(self.requested_a)
        self.assertEqual(slot.status, StepContributionStatuses.SUBMITTED)
        # In the units of the request's limits, as given.
        self.assertEqual(slot.recommended_limits, {"node_hours": 800, "storage": 50})
        self.assertEqual(
            response.data["contribution"]["recommended_limits"],
            {"node_hours": 800, "storage": 50},
        )

    def test_a_recommendation_may_leave_components_out(self):
        self._recommend_a({"node_hours": 800})
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits, {"node_hours": 800}
        )

    def test_a_recommendation_is_optional(self):
        response = self._submit(self.manager_a, self._slot(self.requested_a))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._slot(self.requested_a).recommended_limits, {})

    def assert_refused(self, recommended, user=None, requested=None):
        slot = self._slot(requested or self.requested_a)
        response = self._submit(user or self.manager_a, slot, recommended)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)
        self.assertEqual(slot.recommended_limits, {})
        return response

    def test_a_component_the_proposal_does_not_request_is_refused(self):
        # The offering bills GPUs by their limit, but none were requested.
        response = self.assert_refused({"gpu": 4})
        self.assertIn("gpu", str(response.data))
        # Offering B's request leaves storage out.
        self.assert_refused(
            {"storage": 10}, user=self.manager_b, requested=self.requested_b
        )

    def test_a_component_the_offering_does_not_have_is_refused(self):
        self.assert_refused({"ram": 16})

    def test_amounts_must_be_non_negative_numbers(self):
        self.assert_refused({"node_hours": -1})
        self.assert_refused({"node_hours": "plenty"})
        self.assert_refused({"node_hours": None})
        self.assert_refused(["node_hours", 800])

    def test_amounts_are_no_finer_than_the_component_takes(self):
        # The components take whole numbers, as their limits do.
        self.assert_refused({"node_hours": 800.5})
        self.assert_refused({"node_hours": 1e30})

    def test_a_component_taking_fractions_takes_them_as_recommendations(self):
        self.requested_a.offering.components.filter(type="storage").update(
            limit_decimal_places=1
        )
        self.assert_refused({"storage": 40.25})
        self._recommend_a({"storage": 40.5})
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits, {"storage": 40.5}
        )

    def test_a_step_not_collecting_them_refuses_recommended_amounts(self):
        models.CallWorkflowStep.objects.filter(pk=self.call_step.pk).update(
            collects_recommended_amounts=False
        )
        response = self.assert_refused({"node_hours": 800})
        self.assertIn("records no recommended amounts", str(response.data))
        response = self._submit(self.manager_a, self._slot(self.requested_a), {})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Such a step has no recommendation to show, not an empty one.
        self.assertIsNone(response.data["contribution"]["recommended_limits"])
        for row in self._get(self.call_manager, "offering_assessments"):
            self.assertIsNone(row["recommended_limits"])

    def test_booleans_are_not_amounts(self):
        # A float field would read true as 1.
        self.assert_refused({"node_hours": True})
        self.assert_refused({"node_hours": False})

    def test_a_numeric_string_is_read_as_the_number_as_for_limits(self):
        self._recommend_a({"node_hours": "800"})
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits, {"node_hours": 800}
        )

    def test_the_recommendation_is_fixed_once_submitted(self):
        self._recommend_a({"node_hours": 800})
        response = self._submit(
            self.manager_a, self._slot(self.requested_a), {"node_hours": 10}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits, {"node_hours": 800}
        )

    def test_reopening_the_contribution_clears_it_with_the_outcome(self):
        self._recommend_a({"node_hours": 800})
        self.proposal.refresh_from_db()
        with transaction.atomic():
            workflow_service.reopen_contribution(
                self.proposal,
                self.instance,
                self._slot(self.requested_a),
                self.call_manager,
                "Please check the storage again.",
            )
        slot = self._slot(self.requested_a)
        self.assertEqual(slot.outcome, "")
        self.assertEqual(slot.recommended_limits, {})
        response = self._submit(self.manager_a, slot, {"node_hours": 700})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits, {"node_hours": 700}
        )


class StepSettingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.state = "draft"
        self.call.save()
        self.step = models.CallWorkflowStep.objects.get(
            call=self.call, key="technical_assessment"
        )
        self.url = factories.CallWorkflowStepFactory.get_url(self.call, self.step)
        self.client.force_authenticate(self.fixture.staff)

    def test_the_setting_is_off_by_default(self):
        self.assertFalse(self.step.collects_recommended_amounts)

    def test_only_a_per_offering_step_collects_recommended_amounts(self):
        self.step.per_requested_offering = False
        self.step.contributor_source = ContributorSources.NONE
        self.step.save()
        response = self.client.patch(
            self.url, {"collects_recommended_amounts": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("collects_recommended_amounts", response.data)

    def test_a_per_offering_step_turns_it_on(self):
        response = self.client.patch(
            self.url,
            {
                "contributor_source": ContributorSources.REQUESTED_OFFERING_TEAM,
                "per_requested_offering": True,
                "outcome_set": OutcomeSets.PER_OFFERING,
                "collects_recommended_amounts": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["collects_recommended_amounts"])
        self.step.refresh_from_db()
        self.assertTrue(self.step.collects_recommended_amounts)


class SeparateAmountsTest(RecommendedAmountsBase):
    def test_requested_recommended_and_awarded_are_returned_apart(self):
        self._recommend_a({"node_hours": 800})
        models.AwardedResource.objects.create(
            proposal=self.proposal,
            requested_resource=self.resource_a,
            requested_offering=self.requested_a,
            limits={"node_hours": 600},
        )

        resources = self._resources(self.call_manager)
        row_a = resources[self.resource_a.uuid.hex]
        self.assertEqual(row_a["limits"], {"node_hours": 1000, "storage": 50})
        self.assertEqual(row_a["recommended_limits"], {"node_hours": 800})
        # Offering B's team has recommended nothing yet.
        self.assertIsNone(resources[self.resource_b.uuid.hex]["recommended_limits"])

        awarded = self._get(self.call_manager, "awarded_resources")
        self.assertEqual([item["limits"] for item in awarded], [{"node_hours": 600}])
        self.assertEqual(
            str(awarded[0]["requested_resource"]).replace("-", ""),
            self.resource_a.uuid.hex,
        )

        assessments = self._by_offering(
            self._get(self.call_manager, "offering_assessments")
        )
        self.assertEqual(
            assessments[self.requested_a.uuid.hex]["recommended_limits"],
            {"node_hours": 800},
        )
        self.assertEqual(
            assessments[self.requested_b.uuid.hex]["recommended_limits"], {}
        )

        slots = self._by_offering(self._get(self.call_manager, "contributions"))
        self.assertEqual(
            slots[self.requested_a.uuid.hex]["recommended_limits"], {"node_hours": 800}
        )

    def test_a_component_the_request_no_longer_asks_for_is_not_shown(self):
        self._recommend_a({"node_hours": 800, "storage": 50})
        # A change of the request drops storage after the assessment.
        self.resource_a.limits = {"node_hours": 1000}
        self.resource_a.save(update_fields=["limits"])

        row_a = self._resources(self.call_manager)[self.resource_a.uuid.hex]
        self.assertEqual(row_a["limits"], {"node_hours": 1000})
        self.assertEqual(row_a["recommended_limits"], {"node_hours": 800})
        # The assessment keeps what was recorded.
        self.assertEqual(
            self._slot(self.requested_a).recommended_limits,
            {"node_hours": 800, "storage": 50},
        )
        slots = self._by_offering(self._get(self.call_manager, "contributions"))
        self.assertEqual(
            slots[self.requested_a.uuid.hex]["recommended_limits"],
            {"node_hours": 800, "storage": 50},
        )

    def test_the_step_setting_is_read_without_a_query_of_its_own(self):
        self._recommend_a({"node_hours": 800})
        self.client.force_authenticate(self.call_manager)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self._url("contributions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # The step comes joined to its contributions, never loaded per row.
        own = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "proposal_callworkflowstep"' in query["sql"]
            and f"= {self.call_step.pk}" in query["sql"]
        ]
        self.assertEqual(own, [])

    def assert_components_loaded_at_once(self, action, rows, **params):
        """``action`` lists both offerings' assessments with the components
        an amount may be recommended of, loaded in one go."""
        self.client.force_authenticate(self.call_manager)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self._url(action), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        listed = self._by_offering(rows(response.data))
        self.assertEqual(
            {uuid: row["recommendable_components"] for uuid, row in listed.items()},
            {
                self.requested_a.uuid.hex: ["node_hours", "storage"],
                self.requested_b.uuid.hex: ["node_hours"],
            },
        )
        loads = [
            query["sql"]
            for query in queries.captured_queries
            if 'FROM "marketplace_plancomponent"' in query["sql"]
        ]
        self.assertEqual(len(loads), 1, loads)

    def _recommend_both(self):
        self._recommend_a()
        response = self._submit(self.manager_b, self._slot(self.requested_b))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_form_responses_load_the_components_at_once(self):
        self.call_step.checklist = checklist_factories.ChecklistFactory()
        self.call_step.save(update_fields=["checklist"])
        self.assert_components_loaded_at_once(
            "step-checklist-responses",
            lambda data: data,
            step_uuid=self.call_step.uuid.hex,
        )

    def test_the_inputs_of_a_later_step_load_the_components_at_once(self):
        self._recommend_both()
        later = self.proposal.workflow_step_instances.filter(
            order__gt=self.instance.order
        ).first()
        assert later is not None
        later.input_steps.set([self.call_step])
        self.assert_components_loaded_at_once(
            "step_inputs",
            lambda data: data[0]["contributions"],
            step_uuid=later.call_step.uuid.hex,
        )

    def test_a_released_report_loads_the_components_at_once(self):
        self._recommend_both()
        self.call_step.release_to_applicant = True
        self.call_step.save(update_fields=["release_to_applicant"])
        self.proposal.workflow_step_instances.filter(pk=self.instance.pk).update(
            released_at=timezone.now()
        )
        self.assert_components_loaded_at_once(
            "released_reports", lambda data: data[0]["contributions"]
        )

    def test_listing_requested_resources_loads_recommendations_once(self):
        self._recommend_a({"node_hours": 800})
        for _ in range(3):
            factories.RequestedResourceFactory(
                proposal=self.proposal,
                requested_offering=self.requested_a,
                limits={"node_hours": 10},
            )
        with mock.patch.object(
            contributions, "recommendations", wraps=contributions.recommendations
        ) as loaded:
            rows = self._get(self.call_manager, "resources")
        self.assertEqual(len(rows), 5)
        # One lookup for the whole list, whatever its length.
        self.assertEqual(loaded.call_count, 1)
        recommended = [
            row["recommended_limits"]
            for row in rows
            if str(row["requested_offering"]["uuid"]).replace("-", "")
            == self.requested_a.uuid.hex
        ]
        # Per requested offering: every request of offering A shows it.
        self.assertEqual(recommended, [{"node_hours": 800}] * 4)


class ReadAccessTest(RecommendedAmountsBase):
    def test_the_offering_team_reads_its_own_recommendation(self):
        self._recommend_a({"node_hours": 800})
        slots = self._by_offering(self._get(self.manager_a, "contributions"))
        self.assertEqual(
            slots[self.requested_a.uuid.hex]["recommended_limits"], {"node_hours": 800}
        )
        resources = self._resources(self.manager_a)
        self.assertEqual(
            resources[self.resource_a.uuid.hex]["recommended_limits"],
            {"node_hours": 800},
        )

    def test_another_offering_team_does_not_read_it(self):
        self._recommend_a({"node_hours": 800})
        slots = self._by_offering(self._get(self.manager_b, "contributions"))
        self.assertNotIn(self.requested_a.uuid.hex, slots)
        for row in self._resources(self.manager_b).values():
            self.assertIsNone(row["recommended_limits"])

    def test_an_evaluator_reads_it_as_far_as_the_contribution(self):
        self._recommend_a({"node_hours": 800})
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        slot = self._slot(self.requested_a)
        access = contributions.Access(reviewer)
        self.assertFalse(access.can_read(slot))
        self.assertFalse(access.reads_recommended_limits(slot))
        self.assertEqual(
            contributions.recommendations(access, [self.proposal.pk]),
            {self.proposal.pk: {}},
        )

    def test_the_applicant_does_not_read_it_before_the_report_is_released(self):
        self._recommend_a({"node_hours": 800})
        slots = self._by_offering(self._get(self.applicant, "contributions"))
        # The verdict is shown to the applicant; the recommendation is not.
        self.assertEqual(
            slots[self.requested_a.uuid.hex]["outcome"], ContributionOutcomes.ACCEPTED
        )
        self.assertIsNone(slots[self.requested_a.uuid.hex]["recommended_limits"])
        resources = self._resources(self.applicant)
        self.assertEqual(
            resources[self.resource_a.uuid.hex]["limits"],
            {"node_hours": 1000, "storage": 50},
        )
        self.assertIsNone(resources[self.resource_a.uuid.hex]["recommended_limits"])
        for row in self._get(self.applicant, "offering_assessments"):
            self.assertIsNone(row["recommended_limits"])

    def test_the_applicant_reads_it_once_the_report_is_released(self):
        self._recommend_a({"node_hours": 800})
        self.call_step.release_to_applicant = True
        self.call_step.full_clean()
        self.call_step.save(update_fields=["release_to_applicant"])
        self.instance.released_at = timezone.now()
        self.instance.save(update_fields=["released_at"])

        slots = self._by_offering(self._get(self.applicant, "contributions"))
        self.assertEqual(
            slots[self.requested_a.uuid.hex]["recommended_limits"], {"node_hours": 800}
        )
        resources = self._resources(self.applicant)
        self.assertEqual(
            resources[self.resource_a.uuid.hex]["recommended_limits"],
            {"node_hours": 800},
        )

    def test_a_report_released_as_an_edited_text_keeps_it_from_the_applicant(self):
        self._recommend_a({"node_hours": 800})
        self.call_step.release_to_applicant = True
        self.call_step.save(update_fields=["release_to_applicant"])
        self.instance.released_at = timezone.now()
        self.instance.released_text = "The partitions fit."
        self.instance.save(update_fields=["released_at", "released_text"])
        slots = self._by_offering(self._get(self.applicant, "contributions"))
        self.assertIsNone(slots[self.requested_a.uuid.hex]["recommended_limits"])


class RankingPrefillTest(RecommendedAmountsBase):
    def setUp(self):
        super().setUp()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)

    def _rank(self, **extra):
        self.client.force_authenticate(self.call_manager)
        return self.client.post(
            RANKINGS_URL,
            {
                "round": self.fixture.round.uuid.hex,
                "proposal": self.proposal.uuid.hex,
                "rank": 1,
                **extra,
            },
            format="json",
        )

    def test_a_new_ranking_starts_from_the_recommendations(self):
        self._recommend_a({"node_hours": 800, "storage": 40})
        response = self._rank()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["recommended_resources"],
            {self.requested_a.uuid.hex: {"node_hours": 800, "storage": 40}},
        )

    def test_components_the_request_no_longer_asks_for_are_left_out(self):
        self._recommend_a({"node_hours": 800, "storage": 40})
        response = self._submit(
            self.manager_b, self._slot(self.requested_b), {"node_hours": 200}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Changes of the requests drop storage from A, and all of B's.
        self.resource_a.limits = {"node_hours": 1000}
        self.resource_a.save(update_fields=["limits"])
        self.resource_b.limits = {}
        self.resource_b.save(update_fields=["limits"])

        response = self._rank()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(
            response.data["recommended_resources"],
            {self.requested_a.uuid.hex: {"node_hours": 800}},
        )

    def test_a_recommendation_given_with_the_ranking_stands(self):
        self._recommend_a({"node_hours": 800})
        response = self._rank(recommended_resources={})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["recommended_resources"], {})


class TemplateSettingTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.manager = factories.CallManagingOrganisationFactory()

    def test_eurohpc_templates_collect_recommended_amounts(self):
        for name in ("ai_for_science", "regular_access"):
            with self.subTest(template=name):
                steps = {
                    step["key"]: step
                    for step in call_templates.load(name)["workflow_steps"]
                }
                self.assertTrue(
                    steps["technical_assessment"]["collects_recommended_amounts"]
                )
                self.assertFalse(
                    steps["extension_assessment"].get(
                        "collects_recommended_amounts", False
                    )
                )

    def test_an_imported_template_turns_it_on_for_the_technical_assessment(self):
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {
                "manager": self.manager.uuid.hex,
                "call_data": call_templates.load("ai_for_science"),
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        call = models.Call.objects.get(uuid=response.data["call_uuid"])
        self.assertTrue(
            call.workflow_steps.get(
                key="technical_assessment"
            ).collects_recommended_amounts
        )
        self.assertFalse(
            call.workflow_steps.get(
                key="extension_assessment"
            ).collects_recommended_amounts
        )
