from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.shared.log import acting_user

from . import models


def log_offering_user_initial_password_revealed(
    offering_user: models.OfferingUser, user
):
    """Audit a reveal of an initial password, as an API key's reveal is audited.

    The view refuses impersonation; were it ever admitted, the message would
    name the impersonator, as an API key's reveal does.
    """
    event_logger.emit(
        f"Initial password of user {event_logger.literal(offering_user.user)} in "
        f"offering {event_logger.literal(offering_user.offering.name)} has been "
        f"revealed to {event_logger.literal(acting_user(user))}.",
        event_type=EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_REVEALED,
        event_context={"offering_user": offering_user},
        scopes=[offering_user.offering, offering_user.offering.customer],
    )
