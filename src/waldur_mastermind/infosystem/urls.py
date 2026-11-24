from . import views
from .drim import views as dr_views


def register_in(router):
    router.register(r"infosystems", views.InfosystemViewSet, basename="infosystem")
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
        r"infosystem-dr-operations",
        dr_views.DROperationViewSet,
        basename="infosystem-dr-operation",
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
