from __future__ import annotations

from dataclasses import dataclass

from waldur_mastermind.marketplace.plugin_options import option
from waldur_mastermind.marketplace.secret_options import SecretOptions

MAX_ORDER_NOTIFICATION_EMAILS = 10
MAX_ORDER_NOTIFICATION_ROLES = 10


@dataclass(frozen=True, repr=False)
class OrderNotificationSecretOptions(SecretOptions):
    """Who gets told about a new order.

    Declared as secret options rather than plugin options: plugin_options is
    rendered to every marketplace consumer (public offering endpoint, order and
    resource serializers), and provider-internal mailboxes are contact details,
    not catalogue data. secret_options is gated by can_see_secret_options, so
    only the provider organization sees these.
    """

    order_notification_emails: tuple[str, ...] = option(
        default=(),
        item_format="email",
        allow_empty=True,
        max_length=MAX_ORDER_NOTIFICATION_EMAILS,
        help_text="Email addresses notified about every new order for this "
        "offering, once the consumer side has approved it, or when it is placed "
        "if it needs no consumer approval. Provider approval is not awaited. "
        "Intended for "
        "provider-side mailboxes which do not belong to a Waldur user, so these "
        "addresses are notified even if a user with the same address disabled "
        f"notifications. At most {MAX_ORDER_NOTIFICATION_EMAILS} addresses.",
    )
    order_notification_roles: tuple[str, ...] = option(
        default=(),
        allow_empty=True,
        max_length=MAX_ORDER_NOTIFICATION_ROLES,
        help_text="List of organization or offering role names (e.g. "
        "'CUSTOMER.OWNER', 'OFFERING.MANAGER') whose holders are notified about "
        "every new order for this offering, once the consumer side has approved "
        "it, or when it is placed if it needs no consumer approval. Provider "
        "approval is not awaited. Names are resolved on the provider organization and on "
        "the offering itself. Users who disabled notifications in their profile "
        f"are skipped. At most {MAX_ORDER_NOTIFICATION_ROLES} names.",
    )
