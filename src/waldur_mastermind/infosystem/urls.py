from django.urls import re_path

from . import views
from .drim import views as dr_views

urlpatterns = [
    re_path(
        r"^api/public/dr-status/(?P<token>[A-Za-z0-9_-]{1,128})/$",
        dr_views.PublicDRStatusView.as_view(),
        name="public-dr-status",
    ),
]


def register_in(router):
    router.register(r"infosystems", views.InfosystemViewSet, basename="infosystem")
    router.register(
        r"infosystem-environments",
        views.InfosystemEnvironmentViewSet,
        basename="infosystem-environment",
    )
    router.register(
        r"infosystem-templates",
        views.InfosystemTemplateViewSet,
        basename="infosystem-template",
    )
    router.register(
        r"infosystem-components",
        views.ComponentViewSet,
        basename="infosystem-component",
    )
    router.register(
        r"infosystem-bindings",
        views.BindingViewSet,
        basename="infosystem-binding",
    )
    router.register(
        r"infosystem-dependencies",
        views.DependencyViewSet,
        basename="infosystem-dependency",
    )
    router.register(
        r"infosystem-offering-promises",
        views.OfferingPromiseViewSet,
        basename="infosystem-offering-promise",
    )
    router.register(
        r"infosystem-dr-operations",
        dr_views.DROperationViewSet,
        basename="infosystem-dr-operation",
    )
    router.register(
        r"infosystem-dr-gates",
        dr_views.DRGateViewSet,
        basename="infosystem-dr-gate",
    )
    router.register(
        r"infosystem-dr-packages",
        dr_views.DRPackageViewSet,
        basename="infosystem-dr-package",
    )
    router.register(
        r"infosystem-dr-stores",
        dr_views.DRStoreViewSet,
        basename="infosystem-dr-store",
    )
    router.register(
        r"infosystem-dr-profiles",
        dr_views.DRProfileViewSet,
        basename="infosystem-dr-profile",
    )
    router.register(
        r"infosystem-dr-validations",
        dr_views.DRValidationRunViewSet,
        basename="infosystem-dr-validation",
    )
    router.register(
        r"infosystem-dr-status-links",
        dr_views.DRStatusLinkViewSet,
        basename="infosystem-dr-status-link",
    )
