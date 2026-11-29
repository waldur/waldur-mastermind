"""Whether the infosystems, or one of their modules, are on.

Their features are user-scoped: an operator may turn them on for selected
users only (Administration → Features), as a pilot. A request is answered for
the signed-in user. Work no user drives (the binding sync, the DR tasks, a
public status link, a DR service's token) runs while the feature is on for
anyone, so that it keeps serving what the selected users set up.
"""

from collections.abc import Callable

from waldur_core.core import features

from . import enums


def _required(key: str) -> tuple[str, ...]:
    """A module works only while the infosystems themselves are on too."""
    return (enums.FEATURE,) if key == enums.FEATURE else (enums.FEATURE, key)


def _module_allowed(key: str) -> bool:
    """A portal that conceals prices has no cost estimation."""
    return not (
        key == enums.COST_ESTIMATION and features.is_enabled(enums.CONCEAL_PRICES)
    )


def _all_on(key: str, is_on: Callable[[str], bool]) -> bool:
    return _module_allowed(key) and all(is_on(k) for k in _required(key))


def is_on(key: str, user) -> bool:
    """Whether ``key`` is on for ``user``: globally, or by a feature rule
    that selects the user."""
    targeted: frozenset[str] | None = None

    def on(k: str) -> bool:
        nonlocal targeted
        if features.is_enabled(k):
            return True
        if not features.is_user_scoped(k):
            return False
        # The user's rules are evaluated once, whichever keys are asked.
        if targeted is None:
            targeted = features.targeted_keys(user)
        return k in targeted

    return _all_on(key, on)


def is_on_for_anyone(key: str) -> bool:
    """Whether ``key`` is on for at least someone: globally, or for the users
    an active feature rule selects. The infosystems and the module must be
    on for one same user: two rules for different users do not add up."""
    return _module_allowed(key) and features.are_enabled_for_anyone(_required(key))
