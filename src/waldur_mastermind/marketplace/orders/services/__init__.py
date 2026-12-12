"""The one way to place, edit, review, execute and settle marketplace orders.

Every ``Order`` row is built in this package (``scripts/marketplace_metrics.py``,
M1, fails CI on any other), and every post-creation transition of
``Order.state`` passes through one of the commands below, each in the module
of its section (``placement``, ``review``, ``execution``) and imported from
here:

- Placement & edits: ``place_order``, ``draft_order``, ``update_pending_order``,
  ``record_executed_order``, ``order_preview``.
- Review & control: ``advance_new_order``, ``approve_by_consumer``,
  ``confirm_pending_terminate_order``, ``try_apply_auto_approval``,
  ``approve_by_project``, ``approve_by_provider``, ``reject_by_consumer``,
  ``reject_by_provider``, ``cancel_order``, ``retry_order``,
  ``set_order_provider_info``, ``set_order_consumer_info``.
- Execution & settlement: ``start_order_execution``, ``complete_order``,
  ``fail_order``, ``cancel_executing_order``, ``sync_order_state``,
  ``sync_resource_state``.

Every command that locks an ``Order`` locks its ``Resource`` first and the
``Order`` second (``order_checks.lock_resource_then_order``), including
commands that only mean to change the order: saving an order fires receivers
that write its resource, so a command holding the order alone would wait on the
resource while settlement, holding the resource, waits on the order.
"""

from waldur_mastermind.marketplace.orders.option_validation import (  # noqa: F401
    ValidatedOptions,
    check_order_project_options,
    strip_option_secrets,
    validate_deferred_order_options,
    validate_order_options,
    validate_resource_options,
)
from waldur_mastermind.marketplace.orders.order_checks import (  # noqa: F401
    CheckedNewOrder,
    CheckedOrderEdit,
    OrderCheckSkip,
    PendingOrderEdit,
)
from waldur_mastermind.marketplace.orders.previews import Preview  # noqa: F401
from waldur_mastermind.marketplace.orders.services.execution import (  # noqa: F401
    cancel_executing_order,
    complete_order,
    fail_order,
    start_order_execution,
    sync_order_state,
    sync_resource_state,
)
from waldur_mastermind.marketplace.orders.services.placement import (  # noqa: F401
    ORDER_REFUSALS,
    EndDate,
    OrderActor,
    OrderDraft,
    OrderStage,
    build_new_resource,
    build_order,
    draft_order,
    order_preview,
    place_order,
    preview_new_order,
    record_executed_order,
    record_offering_consent,
    refusal_text,
    run_order_checks,
    update_pending_order,
)
from waldur_mastermind.marketplace.orders.services.review import (  # noqa: F401
    UNSET,
    advance_new_order,
    approve_by_consumer,
    approve_by_project,
    approve_by_provider,
    cancel_order,
    confirm_pending_terminate_order,
    reject_by_consumer,
    reject_by_provider,
    retry_order,
    set_order_consumer_info,
    set_order_provider_info,
    try_apply_auto_approval,
)
