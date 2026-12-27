from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access


def any_permission(*permission_functions):
    """Pass if any of the given object-scoped permission checks passes.

    `sources` must stay set: ActionsPermission hands the object only to checks
    that carry it, and a permission_factory check called without one lets
    everybody through. `permission` is left unset; the check describes itself
    as `any_of` the checks it wraps.
    """

    def check(request, view, scope=None):
        for permission_function in permission_functions[:-1]:
            try:
                permission_function(request, view, scope)
                return
            except PermissionDenied:
                pass
        permission_functions[-1](request, view, scope)

    # Read by the permission description; ty knows no attributes on functions.
    check.sources = [  # ty: ignore[missing-attribute]
        source
        for permission_function in permission_functions
        for source in permission_function.sources
    ]
    # Read by access.py off the check function itself.
    check.access_entries = [  # ty: ignore[missing-attribute]
        access.any_of(
            *[
                entry
                for permission_function in permission_functions
                for entry in access.describe_check(permission_function)
            ]
        )
    ]
    # Read by access.py off the check function itself.
    check.needs_object = any(  # ty: ignore[missing-attribute]
        access.needs_object(permission_function)
        for permission_function in permission_functions
    )
    return check
