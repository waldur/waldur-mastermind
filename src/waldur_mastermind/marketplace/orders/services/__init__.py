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
    CheckedNewOrder,
    CheckedOrderEdit,
    EndDate,
    OrderActor,
    OrderCheckSkip,
    OrderDraft,
    OrderStage,
    PendingOrderEdit,
    build_new_resource,
    build_order,
    check_availability,
    check_new_order,
    check_order,
    check_pending_order_edit,
    check_quotas,
    confirm_offering_consent,
    draft_order,
    offering_requires_start_date,
    order_preview,
    place_order,
    preview_new_order,
    record_executed_order,
    refusal_text,
    update_pending_order,
    validate_prepaid_duration_against_component,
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
