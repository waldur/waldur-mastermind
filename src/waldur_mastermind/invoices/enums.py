from django.db import models


class CompensateIn(models.TextChoices):
    """Which invoice a project credit's payment of an earlier invoice goes on.

    Here rather than on ProjectCredit so that the OpenAPI settings can name the
    choice set without importing models.
    """

    # On the invoice open when the payment is made: earlier invoices stay as
    # they were issued.
    CURRENT_MONTH = "current_month", "Current month"
    # On the paid month's own invoice, which changes the total of an invoice
    # already issued, and possibly paid.
    INCURRED_MONTH = "incurred_month", "Month the cost was incurred"


class CreditTransactionChannel(models.TextChoices):
    """How a top-up reached the credit ledger.

    Here rather than on CreditTransaction so that the OpenAPI settings can name
    the choice set without importing models.
    """

    # Typed in by staff, and every movement that is not a top-up.
    MANUAL = "manual", "Manual"
    # Posted by an external system, such as an ERP, with its own reference.
    API = "api", "API"
    # Confirmed by a payment gateway.
    GATEWAY = "gateway", "Payment gateway"


class PolicyPeriods(models.IntegerChoices):
    """The period a policy's limit covers."""

    TOTAL = 1, "Total"
    MONTH_1 = 2, "1 month"
    MONTH_3 = 3, "3 month"
    MONTH_12 = 4, "12 month"


class PaymentTypes(models.TextChoices):
    """How an organization pays, the choices of ``models.PaymentType``."""

    FIXED_PRICE = "fixed_price", "Fixed-price contract"
    MONTHLY_INVOICES = "invoices", "Monthly invoices"
    PAYMENT_GW_MONTHLY = "payment_gw_monthly", "Payment gateways (monthly)"
