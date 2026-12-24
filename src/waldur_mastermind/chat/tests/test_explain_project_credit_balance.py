from decimal import Decimal

from django.test import TestCase

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.explain_project_credit_balance import (
    ExplainProjectCreditBalanceTool,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


class ExplainProjectCreditBalanceToolTest(TestCase):
    def setUp(self):
        self.tool = ExplainProjectCreditBalanceTool()
        self.fixture = ProjectFixture()

    def test_registered_with_account_category(self):
        self.assertIn(ToolName.EXPLAIN_PROJECT_CREDIT_BALANCE, tool_registry)
        self.assertEqual(
            present(
                tool_registry.get(ToolName.EXPLAIN_PROJECT_CREDIT_BALANCE)
            ).definition.category,
            ToolCategory.ACCOUNT,
        )

    def test_requires_uuid_or_name(self):
        result = self.tool.execute(AccessContext(self.fixture.staff), {})
        self.assertEqual(result["type"], "validation_error")

    def test_invalid_uuid_returns_validation_error(self):
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"project_uuid": "not-a-uuid"}
        )
        self.assertEqual(result["type"], "validation_error")

    def test_unknown_project_returns_error(self):
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"project_name": "Nonexistent Phantom"}
        )
        self.assertEqual(result["type"], "error")
        self.assertIn("not found", result["summary"].lower())

    def test_no_credit_configured_branch(self):
        # Project exists but no ProjectCredit / CustomerCredit row.
        result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        self.assertEqual(result["type"], "success")
        self.assertIsNone(result["data"]["project_credit"])
        self.assertIsNone(result["data"]["customer_credit"])
        self.assertIn("no project credit configured", result["summary"].lower())
        assert_matches_output_schema(self.tool, result)

    def test_overdrawn_when_spend_exceeds_value(self):
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        invoices_factories.ProjectCreditFactory(
            project=self.fixture.project, value=Decimal("100")
        )
        invoice = invoices_factories.InvoiceFactory(customer=self.fixture.customer)
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=marketplace_factories.ResourceFactory(
                project=self.fixture.project
            ),
            quantity=10,
            unit_price=Decimal("20"),  # 10 × 20 = 200 > 100 → overdrawn
        )
        result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        self.assertEqual(result["type"], "success")
        self.assertTrue(result["data"]["project_credit"]["is_overdrawn"])
        self.assertIn("OVERDRAWN", result["summary"])
        assert_matches_output_schema(self.tool, result)

    def test_within_budget_when_spend_below_value(self):
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        invoices_factories.ProjectCreditFactory(
            project=self.fixture.project, value=Decimal("1000")
        )
        invoice = invoices_factories.InvoiceFactory(customer=self.fixture.customer)
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=marketplace_factories.ResourceFactory(
                project=self.fixture.project
            ),
            quantity=5,
            unit_price=Decimal("10"),  # 50 < 1000
        )
        result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        self.assertEqual(result["type"], "success")
        self.assertFalse(result["data"]["project_credit"]["is_overdrawn"])
        self.assertEqual(result["data"]["project_credit"]["spent_to_date"], "50.0000")

    def test_includes_customer_credit_envelope(self):
        # CustomerCredit must exist before ProjectCredit
        # (ProjectCredit.save() validates this).
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer,
            value=Decimal("10000"),
            expected_consumption=Decimal("8000"),
        )
        invoices_factories.ProjectCreditFactory(
            project=self.fixture.project, value=Decimal("500")
        )
        result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        cc = result["data"]["customer_credit"]
        self.assertIsNotNone(cc)
        # value is rendered via str(Decimal), e.g. "10000.00000".
        self.assertEqual(Decimal(cc["value"]), Decimal("10000"))
        self.assertEqual(Decimal(cc["expected_consumption"]), Decimal("8000"))
        assert_matches_output_schema(self.tool, result)

    def test_name_fallback(self):
        self.fixture.project.name = "Project Yarrow"
        self.fixture.project.save()
        result = self.tool.execute(
            AccessContext(self.fixture.staff), {"project_name": "yarrow"}
        )
        self.assertEqual(result["type"], "success")
        self.assertEqual(
            result["data"]["project"]["uuid"], str(self.fixture.project.uuid)
        )

    def test_inaccessible_project_returns_not_found(self):
        # A different fixture's project is invisible to this fixture's manager.
        other = ProjectFixture()
        result = self.tool.execute(
            AccessContext(self.fixture.manager),
            {"project_uuid": str(other.project.uuid)},
        )
        self.assertEqual(result["type"], "error")

    def test_project_member_sees_own_credit_but_not_customer_envelope(self):
        # ProjectCredit is readable by project roles — the credit funds their
        # project, and they cannot be told why a resource paused without it.
        # CustomerCredit stays customer-role scoped, so the organization
        # envelope must not leak (matches the REST boundary).
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        invoices_factories.ProjectCreditFactory(
            project=self.fixture.project, value=Decimal("100")
        )
        invoice = invoices_factories.InvoiceFactory(customer=self.fixture.customer)
        invoices_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=marketplace_factories.ResourceFactory(
                project=self.fixture.project
            ),
            quantity=10,
            unit_price=Decimal("20"),  # 200 > 100 → overdrawn
        )
        # Staff (and customer owner) see the overdrawn credit + envelope.
        staff_result = self.tool.execute(
            AccessContext(self.fixture.staff),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        self.assertTrue(staff_result["data"]["project_credit"]["is_overdrawn"])
        self.assertIsNotNone(staff_result["data"]["customer_credit"])
        # Project-only member: own credit resolves, organization credit does not.
        result = self.tool.execute(
            AccessContext(self.fixture.admin),
            {"project_uuid": str(self.fixture.project.uuid)},
        )
        self.assertEqual(result["type"], "success")
        self.assertTrue(result["data"]["project_credit"]["is_overdrawn"])
        self.assertEqual(result["data"]["project_credit"]["value"], "100.00000")
        self.assertIsNone(result["data"]["customer_credit"])
        self.assertIn("OVERDRAWN", result["summary"])

    def test_project_member_denied_credit_of_sibling_project(self):
        # Project roles read the credit of THEIR project only: a sibling
        # project under the same organization must stay invisible.
        invoices_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal("10000")
        )
        sibling = structure_factories.ProjectFactory(customer=self.fixture.customer)
        invoices_factories.ProjectCreditFactory(project=sibling, value=Decimal("500"))

        result = self.tool.execute(
            AccessContext(self.fixture.admin), {"project_uuid": str(sibling.uuid)}
        )
        self.assertEqual(result["type"], "error")
