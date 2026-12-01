from django.urls import re_path

from waldur_mastermind.invoices import views


def register_in(router):
    router.register(r"invoices", views.InvoiceViewSet, basename="invoice")
    router.register(r"invoice-items", views.InvoiceItemViewSet, basename="invoice-item")
    router.register(
        r"payment-profiles",
        views.PaymentProfileViewSet,
        basename="payment-profile",
    )
    router.register(
        r"payments",
        views.PaymentViewSet,
        basename="payment",
    )
    router.register(
        r"customer-credits",
        views.CustomerCreditViewSet,
        basename="customer-credit",
    )
    router.register(
        r"project-credits",
        views.ProjectCreditViewSet,
        basename="project-credit",
    )
    router.register(
        r"credit-transactions",
        views.CreditTransactionViewSet,
        basename="credit-transaction",
    )
    router.register(
        r"customer-affiliates",
        views.CustomerAffiliateViewSet,
        basename="customer-affiliate",
    )
    router.register(
        r"provider-invoice-items",
        views.ProviderInvoiceItemsViewSet,
        basename="provider-invoice-items",
    )


urlpatterns = [
    re_path(
        r"^api/invoice/send-financial-report-by-mail/",
        views.send_financial_report_by_mail,
        name="send-financial-report-by-mail",
    ),
]
