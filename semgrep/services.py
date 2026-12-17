from waldur_core.logging import event_logger


def bad_emit(offering_user):
    # ruleid: event-logger-emit-missing-scopes
    event_logger.emit(
        "Updated",
        event_type="marketplace_offering_user_updated",
        event_context={"offering_user": offering_user},
    )


def ok_emit_with_scopes(offering_user):
    # ok: event-logger-emit-missing-scopes
    event_logger.emit(
        "Updated",
        event_type="marketplace_offering_user_updated",
        event_context={"offering_user": offering_user},
        scopes=[offering_user.offering, offering_user.offering.customer],
    )


def ok_emit_with_kwargs(msg, emit_kwargs):
    # ok: event-logger-emit-missing-scopes
    event_logger.emit(msg, **emit_kwargs)
