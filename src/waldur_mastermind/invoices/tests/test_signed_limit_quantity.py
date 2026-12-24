from decimal import Decimal
from typing import Any, cast

from django.db.models import Sum
from rest_framework import test

from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing_limit import (
    signed_limit_quantity,
    signed_limit_quantity_expression,
)
from waldur_mastermind.invoices.tests import factories as invoice_factories

KEY = billing_discount.DISCOUNT_USAGE_KEY


class SignedLimitQuantityTest(test.APITestCase):
    """The Python rule and the database expression give every item one sign."""

    CASES = [
        # unit price, quantity, details, signed quantity
        (Decimal("10"), Decimal("50"), {}, Decimal("50")),
        (Decimal("-10"), Decimal("10"), {KEY: -10.0}, Decimal("-10")),
        (Decimal("0"), Decimal("20"), {KEY: 20.0}, Decimal("20")),
        (Decimal("0"), Decimal("5"), {KEY: -5.0}, Decimal("-5")),
        # Recorded no volume: the price tells.
        (Decimal("-10"), Decimal("7"), {}, Decimal("-7")),
        (Decimal("0"), Decimal("3"), {}, Decimal("3")),
        # A null volume is no volume: the price tells.
        (Decimal("-10"), Decimal("2"), {KEY: None}, Decimal("-2")),
        (Decimal("10"), Decimal("6"), {KEY: None}, Decimal("6")),
        # The volume wins over the price.
        (Decimal("-10"), Decimal("4"), {KEY: 4.0}, Decimal("4")),
    ]

    def test_python_and_database_rules_agree(self):
        invoice = invoice_factories.InvoiceFactory()
        for unit_price, quantity, details, expected in self.CASES:
            item = invoice_factories.InvoiceItemFactory(
                invoice=invoice,
                unit_price=unit_price,
                quantity=quantity,
                details=details,
            )
            self.assertEqual(signed_limit_quantity(item), expected)
            annotated = (
                invoices_models.InvoiceItem.objects.filter(pk=item.pk)
                .annotate(signed=signed_limit_quantity_expression())
                .get()
            )
            self.assertEqual(cast(Any, annotated).signed, expected)

        total = invoices_models.InvoiceItem.objects.filter(invoice=invoice).aggregate(
            total=Sum(signed_limit_quantity_expression())
        )["total"]
        self.assertEqual(total, sum(expected for *_, expected in self.CASES))
