"""Keep ``django_fsm`` from connecting a ``class_prepared`` receiver per FSM field.

django-fsm-2 up to 4.3.0 connects ``field._collect_transitions`` to
``class_prepared`` for every FSM field of every model class, and each receiver
runs for every class prepared after it. ``migrate`` builds the historical models
again for almost every schema operation, so the receivers pile up by the
thousand and most of the time of an upgrade goes into calling them.

Upstream replaced them with the single receiver below
(https://github.com/django-commons/django-fsm-2/pull/168), which is in no release
yet. Delete this module, and its call in ``apps.py``, once the minimum version in
``pyproject.toml`` has it.
"""

import django_fsm
from django.db.models.signals import class_prepared


def _collect_fsm_transitions(sender, **kwargs):
    # ``_meta.fields`` includes the fields inherited from a concrete parent, so
    # proxies and multi-table children get their transitions as well.
    for field in sender._meta.fields:
        if isinstance(field, django_fsm.FSMFieldMixin):
            field._collect_transitions(sender=sender)


def install_single_fsm_receiver():
    """Has to run before the first model class is created."""
    if hasattr(django_fsm, "_collect_fsm_transitions"):
        return  # this django-fsm-2 has the upstream fix

    mixin = django_fsm.FSMFieldMixin
    original = mixin.contribute_to_class
    if getattr(original, "_waldur_patched", False):
        return

    def contribute_to_class(self, cls, name, private_only=False, **kwargs):
        original(self, cls, name, private_only=private_only, **kwargs)
        class_prepared.disconnect(self._collect_transitions)

    # A marker on the function, read above; ty knows no such attribute.
    contribute_to_class._waldur_patched = True  # ty: ignore[missing-attribute]
    mixin.contribute_to_class = contribute_to_class
    class_prepared.connect(
        _collect_fsm_transitions,
        dispatch_uid="waldur_core.core.fsm_receivers.collect_fsm_transitions",
    )
