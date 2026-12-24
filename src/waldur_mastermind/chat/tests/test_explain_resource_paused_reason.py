from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.permissions.models import Role
from waldur_core.structure.tests.factories import UserFactory
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.explain_resource_paused_reason import (
    ExplainResourcePausedReasonTool,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.resources.utils import pause_for_grace
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.resource_flags import save_flag_changes
from waldur_mastermind.policy.tests import factories as policy_factories


def _attribution_blob(policy_class, policy_uuid, scope_name, limit_cost):
    return {
        "policy_class": policy_class,
        "policy_uuid": policy_uuid,
        "action": "request_pausing",
        "scope_name": scope_name,
        "timestamp": "2026-04-15T08:30:00+00:00",
        "limit_cost": str(limit_cost),
        "actions": "request_pausing",
    }


class ExplainResourcePausedReasonToolTest(TestCase):
    def setUp(self):
        self.tool = ExplainResourcePausedReasonTool()
        self.fixture = ProjectFixture()

    def _make_resource(self, **kwargs):
        return marketplace_factories.ResourceFactory(
            project=self.fixture.project, **kwargs
        )

    def test_registered_with_account_category(self):
        self.assertIn(ToolName.EXPLAIN_RESOURCE_PAUSED_REASON, tool_registry)
        self.assertEqual(
            present(
                tool_registry.get(ToolName.EXPLAIN_RESOURCE_PAUSED_REASON)
            ).definition.category,
            ToolCategory.ACCOUNT,
        )

    def test_requires_uuid_or_name(self):
        result = self.tool.execute(AccessContext(self.fixture.staff), {})
        self.assertEqual(result["type"], "validation_error")

    def test_unknown_resource_returns_error(self):
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_name": "Nonexistent"}
        )
        self.assertEqual(result["type"], "error")

    def test_not_paused_branch(self):
        resource = self._make_resource(name="Calm VM", paused=False)
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(result["data"]["primary_cause"], "not_paused")
        self.assertIn("NOT paused", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_cost_policy_attribution(self):
        # Set up the spend so explain numbers reconcile.
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        invoice = invoices_factories.InvoiceFactory(customer=self.fixture.customer)
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            quantity=1,
            unit_price=Decimal("250"),
        )
        attribution = _attribution_blob(
            "ProjectEstimatedCostPolicy",
            "93000000000000000000000000000001",
            self.fixture.project.name,
            limit_cost="100",
        )
        resource = self._make_resource(
            name="Overdrawn VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(result["data"]["primary_cause"], "cost_policy")
        details = result["data"]["policy_details"]
        self.assertEqual(details["policy_kind"], "ProjectEstimatedCostPolicy")
        self.assertEqual(details["limit_cost"], "100")
        self.assertEqual(Decimal(details["current_spend"]), Decimal("250"))
        self.assertEqual(Decimal(details["exceeded_by"]), Decimal("150"))
        self.assertIn("cost policy", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_unparseable_limit_cost_leaves_exceeded_by_unset(self):
        attribution = _attribution_blob(
            "ProjectEstimatedCostPolicy",
            "93000000000000000000000000000001",
            self.fixture.project.name,
            limit_cost="n/a",
        )
        resource = self._make_resource(
            name="Overdrawn VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        assert_matches_output_schema(self.tool, result)
        self.assertIsNone(result["data"]["policy_details"]["exceeded_by"])

    def test_slurm_grace_attribution(self):
        attribution = _attribution_blob(
            # type(policy).__name__ as written by _save_resource_with_reversion
            "SlurmPeriodicUsagePolicy",
            "93000000000000000000000000000002",
            self.fixture.project.name,
            limit_cost="0",
        )
        attribution["grace_ratio"] = "0.2"
        resource = self._make_resource(
            name="SLURM Overuse VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "slurm_grace")
        self.assertEqual(result["data"]["policy_details"]["grace_ratio"], "0.2")
        self.assertIn("SLURM", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_project_grace_period_pause(self):
        self.fixture.project.end_date = date.today() - timedelta(days=1)
        self.fixture.project.grace_period_days = 30
        self.fixture.project.save()
        attribution = _attribution_blob(
            "SlurmPeriodicUsagePolicy",
            "93000000000000000000000000000002",
            self.fixture.project.name,
            limit_cost="0",
        )
        resource = self._make_resource(
            name="Grace VM",
            paused=True,
            paused_by_grace_period=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "project_grace_period")
        assert_matches_output_schema(self.tool, result)
        self.assertIn("the end date of project", result["summary"])

    def test_manual_pause_no_attribution(self):
        resource = self._make_resource(
            name="Manual Pause VM", paused=True, attributes={}
        )
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "manual")
        self.assertIsNone(result["data"]["attribution"])
        self.assertIn("manual", result["summary"].lower())
        assert_matches_output_schema(self.tool, result)

    def test_staff_pause_is_reported_as_manual(self):
        resource = self._make_resource(name="Staff Pause VM", paused=False)
        resources_services.set_paused(
            resource=resource, paused=True, actor=self.fixture.staff
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "manual")
        self.assertEqual(result["data"]["attribution"]["source"], "staff")
        self.assertIsNone(result["data"]["policy_details"])
        self.assertIn("manually by staff", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_staff_pause_after_a_stale_policy_entry_is_manual(self):
        """A SLURM policy paused and lifted the resource earlier, leaving its
        entry; staff then paused it."""
        stale = _attribution_blob(
            "SlurmPeriodicUsagePolicy",
            "93000000000000000000000000000002",
            self.fixture.project.name,
            limit_cost="0",
        )
        resource = self._make_resource(
            name="Stale Entry VM",
            paused=False,
            attributes={"_policy_attribution": {"paused": stale}},
        )
        resources_services.set_paused(
            resource=resource, paused=True, actor=self.fixture.staff
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "manual")
        self.assertNotIn("SLURM", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_an_entry_recording_a_lift_names_no_policy(self):
        lift = {
            **_attribution_blob(
                "SlurmPeriodicUsagePolicy",
                "93000000000000000000000000000005",
                self.fixture.project.name,
                limit_cost="0",
            ),
            "action": "reset_pausing",
        }
        resource = self._make_resource(
            name="Lifted Entry VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": lift}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["data"]["primary_cause"], "manual")
        self.assertIsNone(result["data"]["attribution"])
        self.assertNotIn("SLURM", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def _explain(self, resource, user=None):
        result = self.tool.execute(
            AccessContext(user or self.fixture.staff),
            {"resource_uuid": str(resource.uuid)},
        )
        self.assertEqual(result["type"], "success")
        assert_matches_output_schema(self.tool, result)
        return result

    def _usage_limit_resource(self, entry=None, **kwargs):
        return self._make_resource(
            name="Capped VM",
            paused=True,
            usage_limit_restriction="paused",
            attributes={
                "_policy_attribution": {"paused": entry or {"source": "usage_limit"}}
            },
            **kwargs,
        )

    def test_usage_limit_pause(self):
        result = self._explain(self._usage_limit_resource())
        self.assertEqual(result["data"]["primary_cause"], "usage_limit")
        self.assertIsNone(result["data"]["policy_details"])
        self.assertNotIn("usage_limit_resumes_at", result["data"])
        self.assertIn("usage limit", result["summary"])
        self.assertNotIn("manual", result["summary"])

    def test_usage_limit_pause_says_when_the_limit_resets(self):
        resumes_at = datetime(2027, 1, 1, tzinfo=UTC)
        result = self._explain(
            self._usage_limit_resource(usage_limit_resumes_at=resumes_at)
        )
        self.assertEqual(
            result["data"]["usage_limit_resumes_at"], resumes_at.isoformat()
        )
        self.assertIn("resets at 2027-01-01 00:00 UTC", result["summary"])

    def test_usage_limit_that_only_downscales_does_not_explain_a_pause(self):
        resource = self._make_resource(
            paused=True, downscaled=True, usage_limit_restriction="downscaled"
        )
        self.assertEqual(self._explain(resource)["data"]["primary_cause"], "manual")

    def test_usage_limit_comes_before_the_grace_period_and_staff(self):
        self.fixture.project.end_date = timezone.localdate() - timedelta(days=1)
        self.fixture.project.save()
        for entry, by_grace_period, also in (
            ({"source": "grace_period"}, True, "The project's end date"),
            ({"source": "staff"}, False, "Staff also paused it"),
        ):
            with self.subTest(entry=entry):
                resource = self._usage_limit_resource(
                    entry, paused_by_grace_period=by_grace_period
                )
                result = self._explain(resource)
                self.assertEqual(result["data"]["primary_cause"], "usage_limit")
                self.assertIn(also, result["summary"])

    def test_policy_that_paused_first_comes_before_the_usage_limit(self):
        entry = _attribution_blob(
            "SlurmPeriodicUsagePolicy",
            "93000000000000000000000000000006",
            self.fixture.project.name,
            limit_cost="0",
        )
        result = self._explain(self._usage_limit_resource(entry))
        self.assertEqual(result["data"]["primary_cause"], "slurm_grace")
        self.assertIn("usage limit is also recorded", result["summary"])

    def test_pause_a_policy_handed_to_the_grace_period_can_be_the_usage_limits(self):
        entry = _attribution_blob(
            "CustomerEstimatedCostPolicy",
            "93000000000000000000000000000007",
            self.fixture.customer.name,
            limit_cost="100",
        )
        result = self._explain(
            self._usage_limit_resource(entry, paused_by_grace_period=True)
        )
        self.assertEqual(result["data"]["primary_cause"], "usage_limit")
        self.assertIsNone(result["data"]["policy_details"])

    def _pause_by_end_dates(self, resource_end=None, project_end=None, grace=None):
        """A resource the grace period paused, with end dates in days from today."""
        today = timezone.localdate()
        project = self.fixture.project
        if project_end is not None:
            project.end_date = today + timedelta(days=project_end)
            project.save()
        resource = self._make_resource(name="Ending VM", paused=False)
        resource.offering.plugin_options = {
            "supports_pausing": True,
            **({} if grace is None else {"grace_period_days": grace}),
        }
        resource.offering.save()
        if resource_end is not None:
            resource.end_date = today + timedelta(days=resource_end)
            resource.save()
        self.assertTrue(pause_for_grace(resource))
        return resource

    def test_pause_by_the_resources_own_end_date(self):
        # In its grace window, past it, and a hard stop on the day itself.
        for resource_end, grace in ((-2, 30), (-40, 30), (0, None)):
            for project_end in (None, 100):
                with self.subTest(end=resource_end, project_end=project_end):
                    resource = self._pause_by_end_dates(
                        resource_end, project_end, grace
                    )
                    result = self._explain(resource)
                    self.assertEqual(
                        result["data"]["primary_cause"], "resource_end_date"
                    )
                    self.assertIn(resource.end_date.isoformat(), result["summary"])
                    self.assertIn(
                        resource.effective_end_date.isoformat(), result["summary"]
                    )
                    self.assertIn("Extending the resource", result["summary"])
                    self.assertEqual(
                        result["data"]["resource"]["end_date"],
                        resource.end_date.isoformat(),
                    )
                    self.assertNotIn("project", result["summary"])

    def test_pause_by_the_project_end_date(self):
        resource = self._pause_by_end_dates(resource_end=100, project_end=-2, grace=30)
        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "project_grace_period")
        self.assertIn("Extending the project end date", result["summary"])
        # The offering's grace length decides, not the project's own (none here).
        self.assertIn(resource.effective_end_date.isoformat(), result["summary"])
        self.assertNotIn("compounds", result["summary"])

    def test_pause_by_both_end_dates_needs_both_extended(self):
        resource = self._pause_by_end_dates(resource_end=-1, project_end=-2, grace=30)
        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "project_grace_period")
        self.assertIn("Extending both end dates", result["summary"])

    def test_pause_by_an_end_date_that_has_moved_since(self):
        resource = self._pause_by_end_dates(resource_end=-2, grace=30)
        type(resource).objects.filter(pk=resource.pk).update(end_date=None)
        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "end_date_moved")
        self.assertIn("no longer", result["summary"])
        self.assertNotIn("Extending", result["summary"])

    def test_a_terminated_resource_gets_no_advice(self):
        for end_date in (None, timezone.localdate() - timedelta(days=2)):
            for state in (ResourceStates.TERMINATING, ResourceStates.TERMINATED):
                with self.subTest(end_date=end_date, state=state):
                    resource = self._pause_by_end_dates(resource_end=-2, grace=30)
                    type(resource).objects.filter(pk=resource.pk).update(
                        end_date=end_date, state=state
                    )
                    summary = self._explain(resource)["summary"]
                    self.assertIn("so the pause stays", summary)
                    self.assertNotIn("Extending", summary)
                    self.assertNotIn("lift", summary)

    def test_an_end_date_reached_during_another_pause_is_named(self):
        policy_entry = _attribution_blob(
            "SlurmPeriodicUsagePolicy",
            "93000000000000000000000000000009",
            self.fixture.project.name,
            limit_cost="0",
        )
        self.fixture.project.end_date = timezone.localdate() - timedelta(days=2)
        self.fixture.project.grace_period_days = 5
        self.fixture.project.save()
        for entry, restriction, cause in (
            ({"source": "usage_limit"}, "paused", "usage_limit"),
            (policy_entry, "", "slurm_grace"),
        ):
            with self.subTest(cause=cause):
                resource = self._make_resource(
                    paused=True,
                    usage_limit_restriction=restriction,
                    end_date=timezone.localdate() - timedelta(days=1),
                    attributes={"_policy_attribution": {"paused": entry}},
                )
                resource.offering.plugin_options = {
                    "supports_pausing": True,
                    "grace_period_days": 30,
                }
                resource.offering.save()
                self.assertFalse(pause_for_grace(resource))
                result = self._explain(resource)
                self.assertEqual(result["data"]["primary_cause"], cause)
                self.assertIn("The resource's end date", result["summary"])
                self.assertIn("The project's end date", result["summary"])
                # The project's own clock is not this resource's.
                self.assertNotIn("effective_end_date", result["summary"])

    def test_usage_limit_pause_names_the_end_date_that_holds_it_too(self):
        resource = self._pause_by_end_dates(resource_end=-2, project_end=100, grace=30)
        type(resource).objects.filter(pk=resource.pk).update(
            usage_limit_restriction="paused"
        )
        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "usage_limit")
        self.assertIn("The resource's end date", result["summary"])
        self.assertNotIn("project", result["summary"])

    def test_organization_cost_policy_pause(self):
        policy = policy_factories.CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, limit_cost=100, actions="request_pausing"
        )
        invoices_factories.InvoiceItemFactory(
            invoice=invoices_factories.InvoiceFactory(customer=self.fixture.customer),
            project=self.fixture.project,
            quantity=1,
            unit_price=Decimal("4321"),
        )
        resource = self._make_resource(name="Org Capped VM", paused=False)
        save_flag_changes(resource, policy, [("request_pausing", "paused", True)])
        self.fixture.customer.project_billing_visibility = "none"
        self.fixture.customer.save(update_fields=["project_billing_visibility"])

        for user in (self.fixture.staff, self.fixture.admin):
            with self.subTest(user=user):
                result = self._explain(resource, user)
                self.assertEqual(result["data"]["primary_cause"], "policy")
                self.assertEqual(
                    result["data"]["policy_details"],
                    {"policy_kind": "CustomerEstimatedCostPolicy"},
                )
                self.assertIn("organization cost policy", result["summary"])
                self.assertNotIn("manual", result["summary"])
                self.assertNotIn("4321", str(result))

    def test_organization_usage_policy_pause(self):
        policy = policy_factories.CustomerComponentUsagePolicyFactory(
            scope=self.fixture.customer, actions="request_pausing"
        )
        resource = self._make_resource(name="Org Usage VM", paused=False)
        save_flag_changes(resource, policy, [("request_pausing", "paused", True)])

        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "policy")
        self.assertIn("organization usage policy", result["summary"])
        self.assertNotIn("usage limit", result["summary"])

    def test_policy_without_a_name_is_named_by_its_class(self):
        entry = _attribution_blob(
            "SomeNewPolicy", "93000000000000000000000000000008", "Scope", "1"
        )
        resource = self._make_resource(
            paused=True, attributes={"_policy_attribution": {"paused": entry}}
        )
        result = self._explain(resource)
        self.assertEqual(result["data"]["primary_cause"], "policy")
        self.assertIn("SomeNewPolicy", result["summary"])

    def test_project_end_date_grace_period_compounds(self):
        # Project past end_date but within grace.
        self.fixture.project.end_date = date.today() - timedelta(days=2)
        self.fixture.project.grace_period_days = 30
        self.fixture.project.save()

        attribution = _attribution_blob(
            "ProjectEstimatedCostPolicy",
            "93000000000000000000000000000003",
            self.fixture.project.name,
            limit_cost="100",
        )
        resource = self._make_resource(
            name="Compound VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )

        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )
        proj = result["data"]["project"]
        self.assertTrue(proj["is_in_grace_period"])
        assert_matches_output_schema(self.tool, result)
        self.assertIn("grace period", result["summary"])

    def test_project_member_spend_visibility_follows_billing_info_flag(self):
        # The resource and its paused attribution are project-scoped, so a
        # project member may legitimately see them. current_spend is summed
        # from InvoiceItems, whose project-scope visibility is gated by the
        # customer's project_billing_visibility: visible by
        # default, hidden once the customer opts out.
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        invoice = invoices_factories.InvoiceFactory(customer=self.fixture.customer)
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            quantity=1,
            unit_price=Decimal("250"),
        )
        attribution = _attribution_blob(
            "ProjectEstimatedCostPolicy",
            "93000000000000000000000000000004",
            self.fixture.project.name,
            limit_cost="100",
        )
        resource = self._make_resource(
            name="Scoped VM",
            paused=True,
            attributes={"_policy_attribution": {"paused": attribution}},
        )
        # Staff sees the real customer spend (250).
        staff_details = self.tool.execute(
            AccessContext(self.fixture.staff), {"resource_uuid": str(resource.uuid)}
        )["data"]["policy_details"]
        self.assertEqual(Decimal(staff_details["current_spend"]), Decimal("250"))
        # With the default flag the project-only member sees the spend too.
        result = self.tool.execute(
            AccessContext(self.fixture.admin), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(
            Decimal(result["data"]["policy_details"]["current_spend"]), Decimal("250")
        )

        self.fixture.customer.project_billing_visibility = "none"
        self.fixture.customer.save(update_fields=["project_billing_visibility"])
        # Once the customer opts out, the member still sees the resource +
        # cause, but the billing total and the policy's limit are left out.
        result = self.tool.execute(
            AccessContext(self.fixture.admin), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(result["data"]["primary_cause"], "cost_policy")
        self.assertEqual(
            result["data"]["policy_details"],
            {"policy_kind": "ProjectEstimatedCostPolicy"},
        )
        self.assertNotIn("limit_cost", result["data"]["attribution"])
        self.assertNotIn("100", result["summary"])

    def test_inaccessible_resource_returns_not_found(self):
        # A non-staff user from another project cannot see this resource.
        other = ProjectFixture()
        resource = self._make_resource(name="Hidden VM", paused=True)
        result = self.tool.execute(
            AccessContext(other.member), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "error")

    def test_project_role_without_list_resources_returns_not_found(self):
        resource = self._make_resource(name="Listed VM", paused=True)
        user = self.fixture.admin
        ProjectRole.ADMIN.delete_permission(PermissionEnum.LIST_RESOURCES)
        result = self.tool.execute(
            AccessContext(user), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "error")

    def test_anonymous_returns_not_found(self):
        resource = self._make_resource(name="Public VM", paused=True)
        result = self.tool.execute(
            AccessContext(AnonymousUser()), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "error")

    def test_direct_resource_role_can_explain(self):
        resource = self._make_resource(name="Shared VM", paused=True)
        role = Role.objects.create(
            name="resource_viewer",
            content_type=ContentType.objects.get_for_model(resource),
            is_system_role=False,
        )
        user = UserFactory()
        resource.add_user(user, role)
        result = self.tool.execute(
            AccessContext(user), {"resource_uuid": str(resource.uuid)}
        )
        self.assertEqual(result["type"], "success")

    def test_disambiguate_by_project_name(self):
        # Two resources with the same name in different projects.
        other = ProjectFixture()
        marketplace_factories.ResourceFactory(project=other.project, name="Twin VM")
        target = self._make_resource(name="Twin VM", paused=True)
        result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {
                "resource_name": "Twin VM",
                "project_name": self.fixture.project.name,
            },
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(result["data"]["resource"]["uuid"], str(target.uuid))
