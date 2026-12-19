"""What a save of an ``Offering`` means to the rest of the platform.

The handlers that followed an offering's state each read the field tracker
from ``post_save`` themselves. ``classify`` now decides it once for a save,
and ``publish_after_save``, connected to ``post_save``, publishes what it
decided (``catalog.events``), so that those handlers subscribe to an event
instead. It is the step that ``resources.lifecycle`` took for resources: the
events come from the save while not every writer is a command yet (#1493).

It decides as the handlers did: a created offering announces that it was
created and nothing else, and a later save announces a change of the state,
the order or report form, the plugin options, the secret options or the
compliance checklist whenever the tracker reports one.
"""

from typing import TYPE_CHECKING

from waldur_core.core import events as domain_events
from waldur_mastermind.marketplace.catalog import events

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog.models import Offering


def classify(offering: "Offering", created: bool) -> list[events.OfferingSaveEvent]:
    """What one save of ``offering`` was, read from its tracker during the
    save (``post_save``), before the tracker resets: its creation, or else a
    state change, a change of the order form, of the report form, of the
    plugin options, of the secret options, then one of the compliance
    checklist."""
    if created:
        return [events.OfferingCreated(offering=offering)]
    tracker = offering.tracker
    found: list[events.OfferingSaveEvent] = []
    if tracker.has_changed("state"):
        found.append(
            events.OfferingStateChanged(
                offering=offering, previous_state=tracker.previous("state")
            )
        )
    if tracker.has_changed("options"):
        found.append(
            events.OfferingOrderFormChanged(
                offering=offering,
                previous_options=tracker.previous("options") or {},
            )
        )
    if tracker.has_changed("resource_options"):
        found.append(
            events.OfferingReportFormChanged(
                offering=offering,
                previous_resource_options=tracker.previous("resource_options") or {},
            )
        )
    if tracker.has_changed("plugin_options"):
        found.append(
            events.OfferingPluginOptionsChanged(
                offering=offering,
                previous_plugin_options=tracker.previous("plugin_options") or {},
            )
        )
    if tracker.has_changed("secret_options"):
        found.append(
            events.OfferingSecretOptionsChanged(
                offering=offering,
                previous_secret_options=tracker.previous("secret_options") or {},
            )
        )
    if tracker.has_changed("compliance_checklist"):
        found.append(
            events.OfferingComplianceChecklistChanged(
                offering=offering,
                previous_checklist_id=_checklist_id(
                    tracker.previous("compliance_checklist")
                ),
            )
        )
    return found


def _checklist_id(checklist) -> int | None:
    """The tracker hands back a foreign key as its id or as the object."""
    if checklist is None or isinstance(checklist, int):
        return checklist
    return checklist.id


def publish_after_save(sender, instance: "Offering", created=False, **kwargs):
    """``post_save`` receiver: publish what this save of ``instance`` was."""
    for event in classify(instance, created):
        domain_events.publish(event)
