"""Server-side confirmation of actions the assistant plans for a user.

A tool whose definition sets ``requires_confirmation`` acts on the user's
behalf (it places an order, say). The model must not be able to trigger it,
by mistake or through a prompt injection, so the action runs only on a token
that came back from the user's own request:

1. A planning tool resolves the complete action and calls ``issue``, which
   stores it and returns a random token. The token goes to the client in the
   live preview frame only: never into anything the model reads, and never
   into the persisted message (see ``_chunk_to_block``).
2. The client sends the token back outside the model's text (the
   ``confirmation_token`` field of the chat stream request), from the thread
   the preview was shown in. ``ToolExecutor`` passes it to the tool,
   separately from the tool arguments; the model's tool calls never carry one.
3. The tool calls ``claim`` inside the transaction that performs the action.
   It locks the row, so the same token confirmed twice at once (two tabs, a
   replay) performs the action once; ``consume`` marks it used once the
   action succeeded. If the action fails the transaction rolls back and the
   token stays usable until it expires.

A preview from a later turn of the same thread withdraws the usable ones
of the same tool from earlier turns there; previews of one turn (several VMs
asked for at once) all stay usable. A user keeps at most ``MAX_OUTSTANDING``
usable previews: beyond that the oldest are withdrawn. Previews are issued
only in a chat thread, the only place they can be confirmed from.
"""

import hashlib
import secrets
from datetime import timedelta

from django.db import connection
from django.utils import timezone

from waldur_mastermind.chat.models import PendingConfirmation
from waldur_mastermind.chat.tools.base import NEEDS_CONFIRMATION
from waldur_mastermind.chat.tools.enums import ToolName

CONFIRMATION_TTL = timedelta(minutes=15)
# Usable previews per user, across threads and tools.
MAX_OUTSTANDING = 20

NOT_VALID = (
    "This confirmation is not valid. Ask the assistant to prepare the preview again."
)
ALREADY_USED = "This preview has already been confirmed."
EXPIRED = "This preview has expired. Ask the assistant to prepare it again."
REVOKED = (
    "This preview is no longer valid: a newer preview replaced it. "
    "Confirm the latest preview, or ask the assistant to prepare it again."
)
OTHER_THREAD = (
    "This preview belongs to another conversation. Confirm it there, "
    "or ask the assistant to prepare it again here."
)


class ConfirmationRefused(Exception):
    """The token can't confirm the action; ``str()`` says why, for the user."""


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _outstanding(user):
    return PendingConfirmation.objects.filter(
        user=user,
        consumed_at__isnull=True,
        revoked_at__isnull=True,
        expires_at__gt=timezone.now(),
    )


def issue(
    user, tool: ToolName, payload: dict, thread, turn: str = ""
) -> tuple[str, PendingConfirmation]:
    """Store ``payload`` as the action ``tool`` performs once ``user`` confirms.

    ``thread`` is the chat thread the preview is shown in and ``turn`` the
    assistant turn there. Returns the token for the client and the stored row.
    """
    now = timezone.now()
    # The previews this turn shows replace those of earlier turns here.
    _outstanding(user).filter(tool=tool.value, thread=thread).exclude(turn=turn).update(
        revoked_at=now
    )
    token = secrets.token_urlsafe(32)
    pending = PendingConfirmation.objects.create(
        user=user,
        tool=tool.value,
        thread=thread,
        turn=turn,
        token_digest=digest(token),
        payload=payload,
        expires_at=now + CONFIRMATION_TTL,
    )
    surplus = list(
        _outstanding(user)
        .order_by("-created", "-id")
        .values_list("id", flat=True)[MAX_OUTSTANDING:]
    )
    if surplus:
        PendingConfirmation.objects.filter(id__in=surplus).update(revoked_at=now)
    return token, pending


def tool_for(token: str | None) -> ToolName | None:
    """The tool a token confirms, or None for a token nobody issued.

    It says nothing about whether the token is still usable or whose it is:
    ``claim`` decides that.
    """
    if not token:
        return None
    tool = (
        PendingConfirmation.objects.filter(token_digest=digest(token))
        .values_list("tool", flat=True)
        .first()
    )
    return ToolName.parse(tool) if tool else None


def claim(token: str | None, user, tool: ToolName, thread=None) -> PendingConfirmation:
    """Lock the confirmation ``token`` gives ``user`` for ``tool`` in ``thread``.

    Call inside the transaction that performs the action, then ``consume``.
    Raises ConfirmationRefused. Another user's token reads as one nobody
    issued.
    """
    if not connection.in_atomic_block:
        raise RuntimeError("claim requires transaction.atomic().")
    if not token:
        raise ConfirmationRefused(NEEDS_CONFIRMATION)
    pending = (
        PendingConfirmation.objects.select_for_update()
        .filter(token_digest=digest(token), user=user, tool=tool.value)
        .first()
    )
    if pending is None:
        raise ConfirmationRefused(NOT_VALID)
    if pending.consumed_at is not None:
        raise ConfirmationRefused(ALREADY_USED)
    if pending.revoked_at is not None:
        raise ConfirmationRefused(REVOKED)
    if pending.expires_at <= timezone.now():
        raise ConfirmationRefused(EXPIRED)
    if pending.thread_id != getattr(thread, "id", None):
        raise ConfirmationRefused(OTHER_THREAD)
    return pending


def consume(pending: PendingConfirmation) -> None:
    pending.consumed_at = timezone.now()
    pending.save(update_fields=["consumed_at", "modified"])


def delete_stale(older_than: timedelta = timedelta(days=1)) -> int:
    """Delete confirmations that expired more than ``older_than`` ago."""
    deleted, _ = PendingConfirmation.objects.filter(
        expires_at__lt=timezone.now() - older_than
    ).delete()
    return deleted
