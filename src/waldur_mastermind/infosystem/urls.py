from . import views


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
