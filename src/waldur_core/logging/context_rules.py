"""What of an event's context its reader may see, beyond the actor's details.

Reading a feed does not always mean reading every figure on it: a project role
follows what a cost policy did, but not necessarily what the project costs. An
app registers a rule from its ``AppConfig.ready()``; the events API and webhook
delivery both read contexts through ``contexts_for``.
"""

from collections.abc import Callable
from typing import Any

from waldur_core.logging.log import event_context_for

# ``rule(user, contexts) -> contexts``, by event id: of the contexts given,
# those the rule changes, as ``user`` may read them. It gets a page of events at
# once, to ask the database once for all of them, and must not change its input.
# ``user`` is None for a webhook without an owner. Staff and support read
# everything, so no rule is asked about them.
ContextRule = Callable[[Any, dict[int, dict]], dict[int, dict]]

_rules: list[ContextRule] = []


def register_context_rule(rule: ContextRule):
    if rule not in _rules:
        _rules.append(rule)


def contexts_for(user, events) -> dict:
    """The context of each of ``events`` as ``user`` may read it, by event id."""
    contexts = {event.pk: event_context_for(user, event.context) for event in events}
    if user is not None and (user.is_staff or user.is_support):
        return contexts
    for rule in _rules:
        contexts.update(
            rule(
                user,
                {pk: ctx for pk, ctx in contexts.items() if isinstance(ctx, dict)},
            )
        )
    return contexts
