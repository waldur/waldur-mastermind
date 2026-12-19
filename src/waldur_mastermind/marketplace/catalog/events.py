"""What a catalog command did to an offering.

``catalog.services`` publishes these (``waldur_core.core.events``) inside the
transaction of the command, once the change is written. Subscribers that must
hold or fall with the change subscribe in the transaction; those with external
effects (messages to agents, Celery tasks) subscribe on commit.

The events carry the offering as the command saved it. Nothing is published
under ``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from waldur_core.structure.models import Customer
    from waldur_mastermind.marketplace.catalog.models import Offering


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingMoved:
    """The offering now belongs to another organization, and so to its
    service provider."""

    offering: "Offering"
    old_customer: "Customer | None"


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingResourceOptionsChanged:
    """The offering's order or resource options were saved, so its resources
    may lack values of resource options they were ordered with."""

    offering: "Offering"


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingStateChanged:
    """A save of the offering changed its state; ``previous_state`` is the
    state it had before.

    Unlike the events above, it is published from ``post_save``
    (``catalog.lifecycle.publish_after_save``), so that every writer of an
    offering's state announces it: the catalog commands, but also the imports,
    the undo of an offering merge, the OpenStack offerings that follow their
    tenant, and the admin. A queryset update announces nothing, as it never
    sent ``post_save``. Once every writer is a command, the commands publish
    it instead (#1493).
    """

    offering: "Offering"
    previous_state: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingPluginOptionsChanged:
    """A save of the offering changed its plugin options, the settings its
    integration reads; ``previous_plugin_options`` are the options it had
    before.

    Published from ``post_save`` (``catalog.lifecycle``), like
    ``OfferingStateChanged``, for every writer of the options. Subscribers
    compare the setting they follow, since any edit of the options announces
    it.
    """

    offering: "Offering"
    previous_plugin_options: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingOrderFormChanged:
    """A save of the offering changed its order form (``options``);
    ``previous_options`` is the form it had before.

    Published from ``post_save`` (``catalog.lifecycle``), for every writer.
    ``OfferingResourceOptionsChanged`` is another fact: a catalog command saved
    the forms, so resources may lack values, whether or not they changed.
    """

    offering: "Offering"
    previous_options: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingReportFormChanged:
    """A save of the offering changed its resource report form
    (``resource_options``); ``previous_resource_options`` is the form it had
    before. Published from ``post_save`` (``catalog.lifecycle``)."""

    offering: "Offering"
    previous_resource_options: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingCreated:
    """The offering was saved for the first time.

    Published from ``post_save`` (``catalog.lifecycle``), like
    ``OfferingStateChanged``, also for a fixture loaded as it is (``raw``),
    as the handlers that follow it ran then too. A created offering announces
    none of the change events: there is nothing it changed from.
    """

    offering: "Offering"


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingSecretOptionsChanged:
    """A save of the offering changed its secret options;
    ``previous_secret_options`` are the options it had before.

    Published from ``post_save`` (``catalog.lifecycle``), like
    ``OfferingPluginOptionsChanged``. The values are decrypted: the event
    stays in the process and is never logged or sent.
    """

    offering: "Offering"
    previous_secret_options: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingComplianceChecklistChanged:
    """A save of the offering changed the compliance checklist its users fill
    in; ``previous_checklist_id`` is the one it asked for before, ``None``
    when it asked for none.

    Published from ``post_save`` (``catalog.lifecycle``), like
    ``OfferingStateChanged``.
    """

    offering: "Offering"
    previous_checklist_id: int | None


#: What one save of an offering may announce (``catalog.lifecycle.classify``).
OfferingSaveEvent = (
    OfferingCreated
    | OfferingStateChanged
    | OfferingOrderFormChanged
    | OfferingReportFormChanged
    | OfferingPluginOptionsChanged
    | OfferingSecretOptionsChanged
    | OfferingComplianceChecklistChanged
)
