"""The credit tools report the balance the credit actually has.

``ProjectCredit.value`` falls as the month-end run draws it, so a balance of
``value`` less the project's lifetime invoice total also deducts everything the
credit never paid. These tests pin each kind of such cost, and the compensated
case that the old formula did get right.
"""

import datetime
from decimal import Decimal

from django.db import connection
from django.db.models import signals
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.explain_project_credit_balance import (
    ExplainProjectCreditBalanceTool,
)
from waldur_mastermind.chat.tools.account.get_customer_credit_overview import (
    GetCustomerCreditOverviewTool,
)
from waldur_mastermind.chat.tools.account.list_overdrawn_projects import (
    ListOverdrawnProjectsTool,
)
from waldur_mastermind.invoices import compensations, handlers, ledger, models
from waldur_mastermind.invoices.tests import factories, fixtures
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.tests import factories as policy_factories


class CreditToolsBase(TestCase):
    def setUp(self):
        self.fixture = fixtures.CreditFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project

    def fund(self, project_value, organization_value=10000, **kwargs):
        customer_credit = self.fixture.customer_credit
        customer_credit.value = Decimal(10000)
        customer_credit.save()
        credit = factories.ProjectCreditFactory(
            project=self.project, value=Decimal(project_value), **kwargs
        )
        # Lowered afterwards: an allocation may not exceed the organization
        # credit when it is made, but may once that credit has been drawn.
        models.CustomerCredit.objects.filter(pk=customer_credit.pk).update(
            value=Decimal(organization_value)
        )
        return credit

    def bill(self, invoice, amount, resource=None):
        return factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.project,
            resource=resource or self.fixture.resource,
            unit_price=Decimal(amount),
            quantity=1,
        )

    def close(self, invoice):
        models.Invoice.objects.filter(pk=invoice.pk).update(
            state=models.Invoice.States.CREATED
        )

    def explain(self, user=None):
        return ExplainProjectCreditBalanceTool().execute(
            AccessContext(user or self.fixture.staff),
            {"project_uuid": self.project.uuid.hex},
        )["data"]["project_credit"]

    def overview_row(self):
        result = GetCustomerCreditOverviewTool().execute(
            AccessContext(self.fixture.staff),
            {"customer_uuid": self.customer.uuid.hex},
        )
        (row,) = result["data"]["projects"]
        return row

    def overdrawn(self):
        return ListOverdrawnProjectsTool().execute(
            AccessContext(self.fixture.staff), {}
        )["data"]["overdrawn_projects"]

    def assert_balance(self, expected, overdrawn=False):
        for figures in (self.explain(), self.overview_row()):
            self.assertEqual(Decimal(figures["balance_remaining"]), Decimal(expected))
            self.assertEqual(figures["is_overdrawn"], overdrawn)


class CreditStandingTest(CreditToolsBase):
    def test_compensation_written_for_a_closed_month_is_counted_once(self):
        with freeze_time("2024-01-15"):
            credit = self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            compensations.MonthlyCompensation(self.customer).apply_compensations()
            self.close(invoice)
        with freeze_time("2024-02-10"):
            credit.refresh_from_db()
            self.assertEqual(credit.value, Decimal(200))
            self.assert_balance(200)
            self.assertEqual(self.overdrawn(), [])

    def test_cost_from_before_the_credit_is_not_deducted(self):
        with freeze_time("2023-12-15"):
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            self.close(invoice)
        with freeze_time("2024-02-10"):
            self.fund(200)
            # The old formula read 200 - 300: overdrawn by 100.
            self.assert_balance(200)
            self.assertEqual(self.overdrawn(), [])

    def test_cost_on_an_offering_the_credit_does_not_cover_is_not_deducted(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            self.fixture.customer_credit.offerings.add(self.fixture.offering)
            uncovered = marketplace_factories.ResourceFactory(project=self.project)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 800, resource=uncovered)
            self.assert_balance(500)
            self.assertEqual(self.overdrawn(), [])

    def test_this_months_cost_is_drawn_live(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            self.assert_balance(200)

    def test_cost_beyond_the_allocation_is_overdrawn(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 600)
            self.assert_balance(0, overdrawn=True)
            self.assertEqual(Decimal(self.explain()["uncovered_this_month"]), 100)
            (row,) = self.overdrawn()
            self.assertEqual(Decimal(row["exceeded_by"]), 100)

    def test_balance_does_not_depend_on_seeing_invoice_items(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            self.customer.project_billing_visibility = "none"
            self.customer.save()
            owner = self.explain(self.fixture.owner)
            member = self.explain(self.fixture.member)
            self.assertEqual(owner["balance_remaining"], member["balance_remaining"])
            self.assertEqual(Decimal(member["balance_remaining"]), 200)


class PolicyParityTest(CreditToolsBase):
    """The tools read the same balance, and the same binding credit, as the
    project cost policy does."""

    SOURCES = {"project": "project", "customer": "organization"}

    def assert_parity(self):
        policy = policy_factories.ProjectEstimatedCostPolicyFactory(scope=self.project)
        balance, source = policy._live_credit_balance_with_source()
        figures = self.explain()
        self.assertEqual(
            Decimal(figures["balance_remaining"]), max(Decimal(0), present(balance))
        )
        self.assertEqual(
            figures["limited_by_organization_credit"],
            self.SOURCES[present(source)] == "organization",
        )
        return figures

    def test_allocation_binds(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            figures = self.assert_parity()
            self.assertEqual(Decimal(figures["balance_remaining"]), 200)
            self.assertFalse(figures["limited_by_organization_credit"])

    def test_organization_credit_binds(self):
        with freeze_time("2024-01-15"):
            self.fund(500, organization_value=100)
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            figures = self.assert_parity()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(Decimal(figures["allocation_balance"]), 400)
            self.assertTrue(figures["limited_by_organization_credit"])
            self.assertEqual(
                figures["overdrawn_reason"], "organization_credit_exhausted"
            )
            result = ExplainProjectCreditBalanceTool().execute(
                AccessContext(self.fixture.staff),
                {"project_uuid": self.project.uuid.hex},
            )
            self.assertIn("organization credit", result["summary"])

    def test_no_organization_credit(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            # Deleting it normally takes the allocations with it, but nothing
            # in the schema ties them together.
            uid = (
                "waldur_mastermind.invoices.delete_project_credits_with_customer_credit"
            )
            signals.pre_delete.disconnect(
                sender=models.CustomerCredit, dispatch_uid=uid
            )
            try:
                models.CustomerCredit.objects.filter(customer=self.customer).delete()
            finally:
                signals.pre_delete.connect(
                    handlers.delete_project_credits_with_customer_credit,
                    sender=models.CustomerCredit,
                    dispatch_uid=uid,
                )
            figures = self.assert_parity()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)

    def test_closed_month(self):
        with freeze_time("2024-01-15"):
            self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            compensations.MonthlyCompensation(self.customer).apply_compensations()
            self.close(invoice)
        with freeze_time("2024-02-10"):
            self.assert_parity()

    def test_compensation_applied_mid_month(self):
        with freeze_time("2024-01-10"):
            self.fund(500)
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 300)
            compensations.MonthlyCompensation(self.customer).apply_compensations()
        with freeze_time("2024-01-20"):
            self.bill(invoice, 100)
            figures = self.assert_parity()
            self.assertEqual(Decimal(figures["balance_remaining"]), 100)

    def test_expired_allocation(self):
        # The month-end run zeroes credits with end_date before the 1st of the
        # next month, then compensates: an end date of 1 January pays nothing
        # of January.
        # The compensation simulation, and so the policy, still counts it as
        # funded; the month's figures here do not.
        with freeze_time("2024-01-15"):
            self.fund(500, end_date=datetime.date(2024, 1, 1))
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            figures = self.explain()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(Decimal(figures["allocation_balance"]), 0)
            self.assertEqual(figures["overdrawn_reason"], "expired")
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 300)

    def test_allocation_ending_next_month_still_pays_this_one(self):
        with freeze_time("2024-01-15"):
            self.fund(500, end_date=datetime.date(2024, 2, 1))
            self.bill(factories.InvoiceFactory(customer=self.customer), 600)
            figures = self.assert_parity()
            self.assertEqual(figures["overdrawn_reason"], "allocation_exhausted")
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 100)

    def test_allocation_ending_on_the_first_pays_the_month_before_only(self):
        # Ends 1 February: paid January, zeroed on 1 March before February is
        # compensated, so February's cost is not covered.
        with freeze_time("2024-02-15"):
            self.fund(500, end_date=datetime.date(2024, 2, 1))
            self.bill(factories.InvoiceFactory(customer=self.customer), 600)
            figures = self.explain()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(figures["overdrawn_reason"], "expired")
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 600)

    def test_expired_allocation_beside_a_funded_one(self):
        # One expired, one funded: the expired one shows nothing to spend
        # although the simulation still draws 250 from it.
        with freeze_time("2024-02-15"):
            self.fund(300, organization_value=400, end_date=datetime.date(2024, 2, 1))
            sibling = structure_factories.ProjectFactory(customer=self.customer)
            factories.ProjectCreditFactory(project=sibling, value=Decimal(100))
            invoice = factories.InvoiceFactory(customer=self.customer)
            self.bill(invoice, 250)
            factories.InvoiceItemFactory(
                invoice=invoice,
                project=sibling,
                resource=marketplace_factories.ResourceFactory(project=sibling),
                unit_price=Decimal(200),
                quantity=1,
            )
            figures = self.explain()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(figures["overdrawn_reason"], "expired")
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 250)

    def test_organization_credit_keeps_only_its_paid_part_past_its_end(self):
        # 900 granted expire before February is paid; the 100 paid stays and
        # pays the first 100 of the month's 300.
        with freeze_time("2024-02-15"):
            self.fund(500, organization_value=900)
            customer_credit = models.CustomerCredit.objects.get(customer=self.customer)
            with ledger.credit_transaction_type(models.CreditTransaction.Types.TOP_UP):
                customer_credit.value += Decimal(100)
                customer_credit.save()
            models.CustomerCredit.objects.filter(pk=customer_credit.pk).update(
                end_date=datetime.date(2024, 2, 1)
            )
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            figures = self.explain()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(Decimal(figures["allocation_balance"]), 400)
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 200)

    def test_organization_credit_granted_part_expiring_pays_nothing(self):
        # All of it granted and ending 1 February: zeroed before February is
        # paid, so the allocation it funds has nothing to draw.
        with freeze_time("2024-02-15"):
            self.fund(500, organization_value=1000)
            models.CustomerCredit.objects.filter(customer=self.customer).update(
                end_date=datetime.date(2024, 2, 1)
            )
            self.bill(factories.InvoiceFactory(customer=self.customer), 300)
            figures = self.explain()
            self.assertEqual(Decimal(figures["balance_remaining"]), 0)
            self.assertEqual(Decimal(figures["allocation_balance"]), 500)
            self.assertTrue(figures["limited_by_organization_credit"])
            self.assertEqual(
                figures["overdrawn_reason"], "organization_credit_exhausted"
            )
            self.assertEqual(Decimal(figures["uncovered_this_month"]), 300)


class QueryCountTest(TestCase):
    """list_overdrawn_projects reads each organization once, however many
    projects it has."""

    def queries(self, projects_per_customer, customers=2):
        staff = structure_factories.UserFactory(is_staff=True)
        with freeze_time("2024-01-15"):
            for _ in range(customers):
                customer = structure_factories.CustomerFactory()
                factories.CustomerCreditFactory(customer=customer, value=Decimal(50))
                invoice = factories.InvoiceFactory(customer=customer)
                for _ in range(projects_per_customer):
                    project = structure_factories.ProjectFactory(customer=customer)
                    factories.ProjectCreditFactory(project=project, value=Decimal(10))
                    factories.InvoiceItemFactory(
                        invoice=invoice,
                        project=project,
                        resource=marketplace_factories.ResourceFactory(project=project),
                        unit_price=Decimal(100),
                        quantity=1,
                    )
            with CaptureQueriesContext(connection) as context:
                result = ListOverdrawnProjectsTool().execute(AccessContext(staff), {})
        return len(context.captured_queries), result["data"]["_total_count"]

    def test_flat_in_projects_per_customer(self):
        few, few_overdrawn = self.queries(1)
        models.ProjectCredit.objects.all().delete()
        many, many_overdrawn = self.queries(4)
        self.assertEqual(few_overdrawn, 2)
        self.assertEqual(many_overdrawn, 8)
        self.assertEqual(few, many)

    def test_constant_per_customer(self):
        # The cost grows with customers, one simulation each; a regression
        # that adds queries per customer shows up as a larger step.
        two, _ = self.queries(1, customers=2)
        models.ProjectCredit.objects.all().delete()
        models.CustomerCredit.objects.all().delete()
        three, _ = self.queries(1, customers=3)
        models.ProjectCredit.objects.all().delete()
        models.CustomerCredit.objects.all().delete()
        four, _ = self.queries(1, customers=4)
        self.assertEqual(three - two, four - three)
        self.assertLessEqual(three - two, 12)
