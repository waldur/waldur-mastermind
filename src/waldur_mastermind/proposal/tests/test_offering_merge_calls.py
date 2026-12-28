"""What an offering merge does to the calls that took the offering in: their
requests, awards, templates, rules, assessments, rankings and extensions name
its components."""

from django.test import TestCase

from waldur_mastermind.marketplace import offering_merge
from waldur_mastermind.marketplace.enums import BillingTypes, OfferingMergeEffects
from waldur_mastermind.marketplace.models import OfferingMerge
from waldur_mastermind.marketplace.offering_merge import (
    OfferingMergeError,
    coverage,
    rows,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests.test_offering_merge import (
    codes,
    make_merge,
    make_offering,
    make_resource,
)
from waldur_mastermind.proposal import contributions, models, rankings, utils
from waldur_mastermind.proposal.enums import ProposalRunStates, WorkflowPhases

from . import factories

RENAMED_FIELDS = {
    "proposal.RequestedResource.limits": 1,
    "proposal.AwardedResource.limits": 1,
    "proposal.CallResourceTemplate.limits": 1,
    "proposal.CallOfferingComponent.component_type": 1,
    "proposal.StepContribution.recommended_limits": 1,
    "proposal.StepContributionVersion.recommended_limits": 1,
    "proposal.ProposalRanking.recommended_resources": 1,
    "proposal.ProposalRun.requested_limits": 1,
    "proposal.ProposalRun.granted_limits": 1,
}


class CallOfferingMergeBase(TestCase):
    source_types: tuple[str, ...] = ("cpu",)
    target_types: tuple[str, ...] = ("vcpu",)

    def setUp(self):
        self.source, self.source_plans, _ = self.make_offering(self.source_types)
        self.target, self.target_plans, _ = self.make_offering(self.target_types)
        self.component_mapping = {
            self.source.uuid.hex: dict(
                zip(self.source_types, self.target_types, strict=False)
            )
        }
        self.requested_offering = self.take_in(self.source, self.source_plans["plan"])

    def make_offering(self, types):
        return make_offering(
            components=tuple((name, BillingTypes.LIMIT) for name in types)
        )

    def take_in(self, offering, plan):
        return factories.RequestedOfferingFactory(offering=offering, plan=plan)

    def add_rule(self, requested_offering, component_type, **kwargs):
        return models.CallOfferingComponent.objects.create(
            requested_offering=requested_offering,
            component_type=component_type,
            **kwargs,
        )

    def add_award(self, requested_offering, limits, **kwargs):
        return models.AwardedResource.objects.create(
            proposal=factories.ProposalFactory(
                round=factories.RoundFactory(call=requested_offering.call)
            ),
            requested_offering=requested_offering,
            limits=limits,
            **kwargs,
        )

    def make_merge(self):
        return make_merge(
            self.target,
            [self.source],
            {self.source_plans["plan"]: self.target_plans["plan"]},
            self.component_mapping,
        )

    def preview(self):
        return offering_merge.preview(self.make_merge())

    def merge(self):
        return offering_merge.execute(self.preview())

    def assert_values(self, expected):
        for (obj, field), value in expected.items():
            obj.refresh_from_db()
            self.assertEqual(getattr(obj, field), value, f"{obj!r}.{field}")


class CallOfferingMergeTest(CallOfferingMergeBase):
    def setUp(self):
        super().setUp()
        self.objects = self.create_call_data(self.requested_offering)
        self.award = self.objects["award"]

    def create_call_data(self, requested_offering):
        offering = requested_offering.offering
        resource = make_resource(offering, requested_offering.plan, limits={"cpu": 1})
        other_offering, other_plan = self.other_offering()
        self.other_resource = make_resource(
            other_offering, other_plan, limits={"cpu": 1}
        )
        self.other_requested_offering = factories.RequestedOfferingFactory(
            call=requested_offering.call, offering=other_offering, plan=other_plan
        )
        award = self.add_award(requested_offering, {"cpu": 3})
        step_instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=award.proposal,
            call_step=factories.CallWorkflowStepFactory(call=requested_offering.call),
        )
        contribution = factories.StepContributionFactory(
            proposal_step=step_instance,
            requested_offering=requested_offering,
            recommended_limits={"cpu": 2},
        )
        change_request = models.ProposalChangeRequest.objects.create(
            proposal=award.proposal,
            step_instance=step_instance,
            contribution=contribution,
            message="Revise recommendation.",
        )
        version = models.StepContributionVersion.objects.create(
            contribution=contribution,
            change_request=change_request,
            recommended_limits={"cpu": 1},
        )
        ranking = models.ProposalRanking.objects.create(
            round=award.proposal.round,
            proposal=award.proposal,
            rank=1,
            recommended_resources=self.ranking_resources(requested_offering, "cpu", 2),
        )
        return {
            "requested_offering": requested_offering,
            "rule": self.add_rule(requested_offering, "cpu", max_per_proposal=10),
            "request": factories.RequestedResourceFactory(
                proposal=award.proposal,
                requested_offering=requested_offering,
                limits={"cpu": 4},
            ),
            "award": award,
            "template": factories.CallResourceTemplateFactory(
                call=requested_offering.call,
                requested_offering=requested_offering,
                limits={"cpu": 5},
            ),
            "contribution": contribution,
            "version": version,
            "ranking": ranking,
            "run": models.ProposalRun.objects.create(
                proposal=award.proposal,
                phase=WorkflowPhases.EXTENSION,
                state=ProposalRunStates.OPEN,
                requested_limits=self.run_limits(resource, "cpu", 6),
                granted_limits=self.run_limits(resource, "cpu", 7),
            ),
            "resource": resource,
            "other_resource": self.other_resource,
            "other_requested_offering": self.other_requested_offering,
        }

    def other_offering(self):
        offering, plans, _ = self.make_offering(("cpu",))
        return offering, plans["plan"]

    def ranking_resources(self, requested_offering, component_type, amount, other=None):
        other_ro = other or self.other_requested_offering
        return {
            requested_offering.uuid.hex: {component_type: amount},
            other_ro.uuid.hex: {"cpu": 9},
        }

    def run_limits(self, resource, component_type, amount, other=None):
        """Limits of a merged resource beside those of another offering's."""
        other_res = other or self.other_resource
        return {
            resource.uuid.hex: {component_type: amount},
            other_res.uuid.hex: {"cpu": 9},
        }

    def values(self, objects, component_type):
        resource = objects["resource"]
        other_resource = objects["other_resource"]
        requested_offering = objects["requested_offering"]
        other_ro = objects["other_requested_offering"]
        return {
            (objects["rule"], "component_type"): component_type,
            (objects["request"], "limits"): {component_type: 4},
            (objects["award"], "limits"): {component_type: 3},
            (objects["template"], "limits"): {component_type: 5},
            (objects["contribution"], "recommended_limits"): {component_type: 2},
            (objects["version"], "recommended_limits"): {component_type: 1},
            (objects["ranking"], "recommended_resources"): self.ranking_resources(
                requested_offering, component_type, 2, other=other_ro
            ),
            (objects["run"], "requested_limits"): self.run_limits(
                resource, component_type, 6, other=other_resource
            ),
            (objects["run"], "granted_limits"): self.run_limits(
                resource, component_type, 7, other=other_resource
            ),
        }

    def test_call_data_follows_the_component_mapping(self):
        merge = self.merge()

        self.assertEqual(merge.state, OfferingMerge.States.DONE)
        self.assert_values(self.values(self.objects, "vcpu"))
        request = self.objects["request"]
        contribution = self.objects["contribution"]
        ranking = self.objects["ranking"]
        request.refresh_from_db()
        contribution.refresh_from_db()
        ranking.refresh_from_db()
        self.assertEqual(
            contributions.still_requested(
                contribution.recommended_limits, request.limits
            ),
            {"vcpu": 2},
        )
        csv_text = rankings.export_csv(
            ranking.round, [ranking], (), ranking.proposal.created_by
        )
        self.assertIn(f"recommended:{self.requested_offering.uuid.hex}:vcpu", csv_text)

    def test_an_award_made_before_the_merge_can_be_ordered_after_it(self):
        self.assertEqual(utils.provision_problem(self.award), "")

        self.merge()

        award = models.AwardedResource.objects.get(pk=self.award.pk)
        self.assertEqual(award.requested_offering.offering, self.target)
        self.assertEqual(utils.provision_problem(award), "")

    def test_the_preview_counts_the_affected_rows(self):
        merge = self.preview()

        counts = merge.preview["counts"]
        self.assertEqual(
            {label: counts[label] for label in RENAMED_FIELDS}, RENAMED_FIELDS
        )
        for label in RENAMED_FIELDS:
            entry = coverage.MERGE_COVERAGE[label]
            self.assertEqual(entry.effect, OfferingMergeEffects.REWRITTEN, label)

    def test_the_affected_rule_is_listed_with_both_types(self):
        entry = coverage.MERGE_COVERAGE["proposal.CallOfferingComponent.component_type"]
        affected = rows.affected_rows(self.preview(), entry)

        [row] = affected.describe(affected.items)

        self.assertEqual((row.old_value, row.new_value), ("cpu", "vcpu"))
        self.assertIn(self.requested_offering.call.name, row.description)
        self.assertNotIn("object (", row.description)

    def test_describing_affected_call_rows_queries_once_per_page(self):
        for _ in range(3):
            self.add_award(self.requested_offering, {"cpu": 2})
        merge = self.preview()
        for label in RENAMED_FIELDS:
            entry = coverage.MERGE_COVERAGE[label]
            affected = rows.affected_rows(merge, entry)
            page = list(affected.items)
            with self.subTest(label=label):
                with self.assertNumQueries(1):
                    described = affected.describe(page)
                self.assertEqual(len(described), len(page))
                for item in described:
                    self.assertNotIn("object (", item.description)

    def test_undo_restores_the_previous_values(self):
        merge = offering_merge.undo(self.merge())

        self.assertEqual(merge.state, OfferingMerge.States.UNDONE)
        self.assert_values(self.values(self.objects, "cpu"))
        self.requested_offering.refresh_from_db()
        self.assertEqual(self.requested_offering.offering, self.source)

    def test_undo_takes_back_what_the_call_added_since_the_merge(self):
        merge = self.merge()
        self.requested_offering.refresh_from_db()
        added = self.add_award(self.requested_offering, {"vcpu": 8})

        offering_merge.undo(merge)

        self.assert_values({(added, "limits"): {"cpu": 8}})

    def test_calls_without_a_merged_offering_are_not_changed(self):
        others = self.create_call_data(self.take_in(*self.other_offering()))

        merge = self.merge()

        self.assert_values(self.values(others, "cpu"))
        offering_merge.undo(merge)
        self.assert_values(self.values(others, "cpu"))

    def test_a_component_only_a_call_names_needs_a_target(self):
        marketplace_factories.OfferingComponentFactory(
            offering=self.source, type="gpu", billing_type=BillingTypes.LIMIT
        )
        merge = self.make_merge()
        self.assertEqual(offering_merge.build_preview(merge)["blockers"], [])

        self.add_award(self.requested_offering, {"gpu": 1})

        [blocker] = offering_merge.build_preview(merge)["blockers"]
        self.assertEqual(blocker["code"], "unmapped_component")
        self.assertEqual(blocker["details"]["component_type"], "gpu")

    def test_forward_merge_blocks_when_an_orphan_rule_already_holds_target_type(self):
        # An archived call may retain a rule for a component type later removed
        # from the source offering that coincides with the target type.
        self.add_rule(self.requested_offering, "vcpu")

        preview = offering_merge.build_preview(self.make_merge())

        self.assertIn("unique_collision", codes(preview["blockers"]))

    def test_undo_is_refused_when_a_moved_call_offering_provisioned_a_resource(self):
        merge = self.merge()
        self.award.refresh_from_db()
        provisioned = make_resource(
            self.target, self.target_plans["plan"], limits={"vcpu": 3}
        )
        self.award.resource = provisioned
        self.award.save(update_fields=["resource"])

        with self.assertRaises(OfferingMergeError) as caught:
            offering_merge.undo(merge)

        self.assertEqual(codes(caught.exception.details), {"unmappable_new_row"})
        self.requested_offering.refresh_from_db()
        self.assertEqual(self.requested_offering.offering, self.target)


class CallComponentSwapTest(CallOfferingMergeBase):
    """The target has the source's component types, each for the other one."""

    source_types = ("cpu", "core")
    target_types = ("core", "cpu")

    def setUp(self):
        super().setUp()
        self.cpu_rule = self.add_rule(self.requested_offering, "cpu")
        self.core_rule = self.add_rule(self.requested_offering, "core")
        self.award = self.add_award(self.requested_offering, {"cpu": 1, "core": 2})

    def values(self, first, second):
        return {
            (self.cpu_rule, "component_type"): first,
            (self.core_rule, "component_type"): second,
            (self.award, "limits"): {first: 1, second: 2},
        }

    def test_swapped_types_are_renamed_and_restored(self):
        merge = self.merge()
        self.assert_values(self.values("core", "cpu"))

        offering_merge.undo(merge)
        self.assert_values(self.values("cpu", "core"))

    def test_undo_of_a_merge_that_did_not_rename_calls_leaves_them_alone(self):
        """Merges executed before calls were covered have no count for them."""
        merge = self.merge()
        for label in RENAMED_FIELDS:
            del merge.preview["counts"][label]
        merge.save(update_fields=["preview"])

        offering_merge.undo(merge)

        self.assert_values(self.values("core", "cpu"))


class CallRuleCollisionTest(CallOfferingMergeBase):
    target_types = ("vcpu", "cpu")

    def test_undo_is_refused_when_two_rules_would_name_one_component(self):
        rule = self.add_rule(self.requested_offering, "cpu")
        merge = self.merge()
        # The target's own cpu, which the source has no counterpart for.
        self.requested_offering.refresh_from_db()
        self.add_rule(self.requested_offering, "cpu")

        with self.assertRaises(OfferingMergeError) as caught:
            offering_merge.undo(merge)

        self.assertEqual(codes(caught.exception.details), {"unmappable_new_row"})
        self.assert_values({(rule, "component_type"): "vcpu"})

    def test_undo_is_refused_for_new_rule_on_unmapped_target_component_alone(self):
        merge = self.merge()
        self.requested_offering.refresh_from_db()
        # Without a pre-existing rule there is no DB collision, yet leaving
        # "cpu" as-is would silently bind it to the source's own cpu component.
        rule = self.add_rule(self.requested_offering, "cpu")

        with self.assertRaises(OfferingMergeError) as caught:
            offering_merge.undo(merge)

        self.assertEqual(codes(caught.exception.details), {"unmappable_new_row"})
        self.assert_values({(rule, "component_type"): "cpu"})

    def test_undo_is_refused_for_award_naming_unmapped_target_component(self):
        merge = self.merge()
        self.requested_offering.refresh_from_db()
        award = self.add_award(self.requested_offering, {"vcpu": 4, "cpu": 100})

        with self.assertRaises(OfferingMergeError) as caught:
            offering_merge.undo(merge)

        self.assertEqual(codes(caught.exception.details), {"unmappable_new_row"})
        self.assert_values({(award, "limits"): {"vcpu": 4, "cpu": 100}})
