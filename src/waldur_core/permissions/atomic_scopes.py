"""Scopes whose role changes are all or nothing.

Granting a role saves the grant and then sends ``role_granted``. An app whose
receivers do more than follow the grant -- refuse it, or change other roles
along with it -- registers the scope's model in its ``AppConfig.ready()``, and
a grant whose receivers fail is then not kept, whichever path made it.
"""

import contextlib

from django.db import transaction

_models: set[type] = set()


def register_atomic_role_scope(model) -> None:
    _models.add(model)


def role_change_transaction(scope):
    """The context a grant on ``scope`` and its receivers run in."""
    if isinstance(scope, tuple(_models)):
        return transaction.atomic()
    return contextlib.nullcontext()
