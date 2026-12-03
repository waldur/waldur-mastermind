from waldur_mastermind.marketplace.orders import views


def register_urls(router):
    router.register(
        r"marketplace-orders",
        views.OrderViewSet,
        basename="marketplace-order",
    )
    router.register(
        r"marketplace-project-order-auto-approvals",
        views.ProjectOrderAutoApprovalViewSet,
        basename="marketplace-project-order-auto-approval",
    )
    router.register(
        r"marketplace-customer-order-auto-approvals",
        views.CustomerOrderAutoApprovalViewSet,
        basename="marketplace-customer-order-auto-approval",
    )
