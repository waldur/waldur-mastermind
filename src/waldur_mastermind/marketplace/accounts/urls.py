from . import views


def register_urls(router):
    router.register(
        r"marketplace-offering-users",
        views.OfferingUsersViewSet,
        basename="marketplace-offering-user",
    )
    router.register(
        r"marketplace-service-provider-accounts",
        views.ServiceProviderAccountViewSet,
        basename="marketplace-service-provider-account",
    )
    router.register(
        r"marketplace-offering-user-checklist-completions",
        views.OfferingUserChecklistCompletionsViewSet,
        basename="marketplace-offering-user-checklist-completion",
    )
    router.register(
        r"marketplace-robot-accounts",
        views.RobotAccountViewSet,
        basename="marketplace-robot-account",
    )
    router.register(
        r"marketplace-project-service-accounts",
        views.ProjectServiceAccountViewSet,
        basename="marketplace-project-service-account",
    )
    router.register(
        r"marketplace-customer-service-accounts",
        views.CustomerServiceAccountViewSet,
        basename="marketplace-customer-service-account",
    )
    router.register(
        r"marketplace-course-accounts",
        views.CourseAccountViewSet,
        basename="marketplace-course-account",
    )
