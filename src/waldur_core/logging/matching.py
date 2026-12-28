"""Notifications sent to a user's address before they were linked to the user
(waldur/waldur-mastermind#1646).

While staff turn on ``NOTIFICATIONS_MATCH_BY_ADDRESS`` for the deployment
(off by default), every user also sees, read-only, the rows recorded by
address alone that were sent to their address:

- per-recipient records without a user (``NotificationDelivery``), unless
  the notification is sensitive;
- email log rows within the record retention period that have no
  per-recipient record (mail from before the records, and mail sent without
  ``broadcast_mail``), unless they show a removed secret or a link that
  carried one.

Users do not choose it: one who could turn it on for themselves could read
the mail others sent to their address by mistake. With it on, such mail is
still shown to whoever holds the address, which is why it is off by default.

Only rows sent since the user took the address count (``email_changed_at``,
else ``date_joined``), only while that date is for the address the user has
now (``email_changed_for``), and only while no other account, active or not,
has it. Taking the address is dated whenever the email changes, and also
whenever another account takes, leaves or is deleted with the same address
(``core.handlers.date_other_holders``); core 0066 dated, at the migration,
every user whose address another account had in its recorded history. So
the per request check reads no history, only two indexed lookups of the
user table (``User.holders_of_address``). Addresses are compared with A-Z
folded only (``fold_address_case``), and an address with any other character
is never matched: Unicode case mapping would let two mailboxes compare
equal.

A write of the email that skips the save handlers -- a queryset update, raw
SQL, or a process still on older code during a rolling deploy -- leaves the
date for another address, so the user matches nothing until a later save
dates the address now. What such a write cannot do is date the others: an
account that leaves a shared address that way leaves the remaining holder
undated. Its own date is still for the address it left, though, and while
any other account's date is for the address, nobody matches by it. The
leaver's next save dates the remaining holder (``date_other_holders`` dates
the holders of the address it last dated, too) and moves its own date to
its new address.

The dating rests on the reversion history of users, which
``delete_stale_user_revisions`` prunes to USER_REVISION_RETENTION_DAYS (730
by default, keeping at least USER_REVISION_KEEP_MINIMUM versions per user).
An earlier holder of the address may be forgotten after that, so rows older
than the period are never matched, whatever NOTIFICATION_DELIVERY_RETENTION_DAYS
says (``matching_window_start``).

The user's own records and the matched rows are one list. It is a UNION ALL
of ``(kind, id, created)`` triples from the three sources, ordered and
paginated by the database, so a page costs the same queries however many
rows match; ``load_rows`` then reads the page's rows by primary key, one
query per table. With the setting off, none of this runs.
"""

import functools
import operator
from datetime import timedelta

from django.conf import settings
from django.db.models import (
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Value,
)
from django.utils import timezone

from waldur_core.core import fields as core_fields
from waldur_core.core import hooks as core_hooks
from waldur_core.core.models import User
from waldur_core.core.settings_groups import UserProfileSettings
from waldur_core.core.utils import (
    REDACTED,
    fold_address_case,
    fold_address_case_sql,
    is_uuid_like,
)
from waldur_core.logging.models import (
    EmailLog,
    MatchedNotificationSeen,
    NotificationDelivery,
    NotificationSource,
)
from waldur_core.logging.settings_groups import EventDeliverySettings

# What a row of the merged list is.
OWN = 0
MATCHED_RECORD = 1
MATCHED_EMAIL_LOG = 2


def is_enabled() -> bool:
    return bool(EventDeliverySettings.load().notifications_match_by_address)


def matching_address(user) -> str | None:
    """The address whose rows ``user`` sees, or None: the setting is off, the
    user has no address, one with a character outside ASCII or with spaces
    around it (which the other holders, compared as stored, would not
    share), its date is for another address, or another account, active or
    not, has the address now or is still dated for it."""
    if not is_enabled():
        return None
    address = user.email or ""
    if not address or not address.isascii() or address != address.strip():
        return None
    if fold_address_case(address) != user.email_changed_for:
        # Taken by a write that did not date it.
        return None
    if User.holders_of_address(address).exclude(pk=user.pk).exists():
        return None
    if (
        User.all_objects.filter(email_changed_for=user.email_changed_for)
        .exclude(pk=user.pk)
        .exists()
    ):
        # Another account's date is still for this address: it left the
        # address by a write that did not date this one, and its next save
        # will.
        return None
    return address


def lower_bound(user):
    """Rows sent before the user took their address are someone else's."""
    if user.email_changed_at and user.email_changed_at > user.date_joined:
        return user.email_changed_at
    return user.date_joined


def _days_ago(days):
    if not days or days <= 0:
        return None
    try:
        return timezone.now() - timedelta(days=days)
    except OverflowError:
        return None


def retention_cutoff():
    """The start of the record retention period; None when it is unlimited."""
    return _days_ago(settings.WALDUR_CORE["NOTIFICATION_DELIVERY_RETENTION_DAYS"])


def history_cutoff():
    """The start of the user history kept (``delete_stale_user_revisions``);
    None when it is kept forever."""
    return _days_ago(UserProfileSettings.load().user_revision_retention_days)


def matching_window_start(user, *, retention=False):
    """The earliest a matched row may have been sent: when the user took the
    address, and no earlier than the user history kept; for email log rows
    (``retention``) also no earlier than the record retention period."""
    since = lower_bound(user)
    for cutoff in (history_cutoff(), retention_cutoff() if retention else None):
        if cutoff is not None and cutoff > since:
            since = cutoff
    return since


def sensitive_notification_keys() -> list[str]:
    return sorted(
        f"{app}.{section['path']}"
        for app, sections in core_hooks.get_notifications().items()
        for section in sections or []
        if section.get("sensitive")
    )


def _seen(user, field):
    return Exists(
        MatchedNotificationSeen.objects.filter(user=user, **{field: OuterRef("pk")})
    )


def matched_deliveries(user, address):
    """Records without a user sent to ``address`` since the user took it,
    and handed to the mail server, of notifications that are not
    sensitive."""
    return (
        NotificationDelivery.objects.alias(email_folded=fold_address_case_sql("email"))
        .filter(
            user__isnull=True,
            # The index on the upper-cased address finds the candidates; the
            # fold keeps those that differ in A-Z case alone.
            email__iexact=address,
            email_folded=fold_address_case(address),
            created__gte=matching_window_start(user),
            # Mail that failed, or was never sent, did not reach the mailbox.
            status=NotificationDelivery.Status.SENT,
        )
        .exclude(notification_key__in=sensitive_notification_keys())
        # Belt and braces: a record never keeps a secret, only its marker.
        .exclude(
            Q(subject__contains=REDACTED)
            | Q(body_text__contains=REDACTED)
            | Q(body_html__contains=REDACTED)
        )
        .alias(matched_seen=_seen(user, "delivery"))
    )


def matched_email_logs(user, address):
    """Email log rows sent to ``address`` since the user took it and within
    the record retention period, which have no per-recipient record and show
    no secret.

    Index-backed: the GIN index on the folded recipients finds the rows sent
    to the address, and the secret markers were read when each row was
    written, so no recipient list or body is scanned per request.
    """
    return (
        EmailLog.objects.filter(
            recipients_folded__contains=[fold_address_case(address)],
            sent_at__gte=matching_window_start(user, retention=True),
            may_carry_secret=False,
        )
        # Mail with records is listed through them.
        .exclude(Exists(NotificationDelivery.objects.filter(email_log=OuterRef("pk"))))
        .alias(matched_seen=_seen(user, "email_log"))
    )


def notification_section_q(sections) -> Q:
    """Rows whose notification key is in any of ``sections`` (not empty)."""
    return functools.reduce(
        operator.or_,
        (Q(notification_key__startswith=f"{section}.") for section in sections),
    )


def _filtered(queryset, params, created_field, has_key):
    """``queryset`` with the list's filters (``MyNotificationFilter``)
    applied to a matched source; ``params`` is its cleaned data."""
    if params.get("notification_key"):
        if not has_key:
            return queryset.none()
        queryset = queryset.filter(notification_key=params["notification_key"])
    if params.get("section"):
        # A log row has no key, so it is in no section.
        if not has_key:
            return queryset.none()
        queryset = queryset.filter(notification_section_q(params["section"]))
    if params.get("status"):
        if not has_key:
            # A log row is mail handed to the mail server.
            if NotificationDelivery.Status.SENT not in params["status"]:
                return queryset.none()
        else:
            queryset = queryset.filter(status__in=params["status"])
    if params.get("unseen") is not None:
        queryset = queryset.filter(matched_seen=not params["unseen"])
    timestamp = core_fields.TimestampField()
    if params.get("created_from") is not None:
        queryset = queryset.filter(
            **{
                f"{created_field}__gte": timestamp.to_internal_value(
                    params["created_from"]
                )
            }
        )
    if params.get("created_to") is not None:
        queryset = queryset.filter(
            **{
                f"{created_field}__lt": timestamp.to_internal_value(
                    params["created_to"]
                )
            }
        )
    return queryset


def _triples(queryset, kind, created_field):
    return (
        queryset.order_by()
        .annotate(
            row_kind=Value(kind, output_field=IntegerField()),
            row_id=F("pk"),
            row_created=F(created_field),
        )
        .values_list("row_kind", "row_id", "row_created")
    )


def merged_rows(own, user, address, params):
    """``(kind, id, created)`` of the user's records ``own`` (already
    filtered) and the rows matched by ``address``, newest first."""
    deliveries = _filtered(
        matched_deliveries(user, address), params, "created", has_key=True
    )
    logs = _filtered(
        matched_email_logs(user, address), params, "sent_at", has_key=False
    )
    return (
        _triples(own, OWN, "created")
        .union(
            _triples(deliveries, MATCHED_RECORD, "created"),
            _triples(logs, MATCHED_EMAIL_LOG, "sent_at"),
            all=True,
        )
        .order_by("-row_created", "row_kind", "-row_id")
    )


def _email_log_row(log, address, seen_at):
    """A log row in the shape of a record, never saved: the user's own
    address stands for every recipient of the mail."""
    row = NotificationDelivery(
        uuid=log.uuid,
        email=address,
        notification_key="",
        subject=log.subject,
        body_text=log.body,
        body_html="",
        status=NotificationDelivery.Status.SENT,
        seen_at=seen_at,
        email_log_id=log.pk,
        # The log keeps the marker where it removed a secret. Rows showing it
        # are kept out (``may_carry_secret``) as long as their flag is current.
        redacted=REDACTED in log.subject or REDACTED in log.body,
    )
    row.created = log.sent_at
    row.notification_source = NotificationSource.EMAIL_LOG
    row.matched_by_address = True
    return row


def _matched_record_row(delivery, seen_at):
    delivery.seen_at = seen_at
    delivery.matched_by_address = True
    return delivery


def _seen_at(user, delivery_ids=(), email_log_ids=()):
    seen = MatchedNotificationSeen.objects.filter(user=user).filter(
        Q(delivery_id__in=delivery_ids) | Q(email_log_id__in=email_log_ids)
    )
    deliveries, logs = {}, {}
    for delivery_id, email_log_id, seen_at in seen.values_list(
        "delivery_id", "email_log_id", "seen_at"
    ):
        if delivery_id:
            deliveries[delivery_id] = seen_at
        else:
            logs[email_log_id] = seen_at
    return deliveries, logs


def load_rows(triples, user, address):
    """The rows of a page of ``merged_rows``, in its order."""
    triples = list(triples)
    delivery_ids = [pk for kind, pk, _ in triples if kind in (OWN, MATCHED_RECORD)]
    matched_ids = [pk for kind, pk, _ in triples if kind == MATCHED_RECORD]
    log_ids = [pk for kind, pk, _ in triples if kind == MATCHED_EMAIL_LOG]
    deliveries = NotificationDelivery.objects.in_bulk(delivery_ids)
    logs = EmailLog.objects.in_bulk(log_ids) if log_ids else {}
    seen_deliveries, seen_logs = (
        _seen_at(user, matched_ids, log_ids) if matched_ids or log_ids else ({}, {})
    )
    rows = []
    for kind, pk, _ in triples:
        if kind == OWN and pk in deliveries:
            rows.append(deliveries[pk])
        elif kind == MATCHED_RECORD and pk in deliveries:
            rows.append(_matched_record_row(deliveries[pk], seen_deliveries.get(pk)))
        elif kind == MATCHED_EMAIL_LOG and pk in logs:
            rows.append(_email_log_row(logs[pk], address, seen_logs.get(pk)))
    return rows


def find_matched(user, address, uuid):
    """The row matched by ``address`` whose uuid is ``uuid``, or None."""
    if not is_uuid_like(uuid):
        return None
    delivery = matched_deliveries(user, address).filter(uuid=uuid).first()
    if delivery is not None:
        seen, _ = _seen_at(user, delivery_ids=[delivery.pk])
        return _matched_record_row(delivery, seen.get(delivery.pk))
    log = matched_email_logs(user, address).filter(uuid=uuid).first()
    if log is not None:
        _, seen = _seen_at(user, email_log_ids=[log.pk])
        return _email_log_row(log, address, seen.get(log.pk))
    return None


def mark_seen(user, row):
    """Record that ``user`` opened a matched ``row``; the first opening is
    kept."""
    if row.notification_source == NotificationSource.EMAIL_LOG:
        target = {"email_log_id": row.email_log_id}
    else:
        target = {"delivery_id": row.pk}
    seen, _ = MatchedNotificationSeen.objects.get_or_create(
        user=user, **target, defaults={"seen_at": timezone.now()}
    )
    row.seen_at = seen.seen_at
    return row


def mark_all_seen(user, address, now):
    """Record every unopened row matched by ``address`` as opened now."""
    rows = [
        MatchedNotificationSeen(user=user, delivery_id=pk, seen_at=now)
        for pk in matched_deliveries(user, address)
        .filter(matched_seen=False)
        .values_list("pk", flat=True)
    ]
    rows += [
        MatchedNotificationSeen(user=user, email_log_id=pk, seen_at=now)
        for pk in matched_email_logs(user, address)
        .filter(matched_seen=False)
        .values_list("pk", flat=True)
    ]
    MatchedNotificationSeen.objects.bulk_create(
        rows, batch_size=1000, ignore_conflicts=True
    )


def summary(user, address) -> dict:
    """``unseen`` and ``new_since_last_visit`` of the rows matched by
    ``address``: one query per source."""
    result = {"unseen": 0, "new_since_last_visit": 0}
    visited = user.notifications_seen_at
    for queryset, created_field in (
        (matched_deliveries(user, address), "created"),
        (matched_email_logs(user, address), "sent_at"),
    ):
        counts = queryset.aggregate(
            unseen=Count("pk", filter=Q(matched_seen=False)),
            new=(
                Count("pk", filter=Q(**{f"{created_field}__gt": visited}))
                if visited
                else Count("pk")
            ),
        )
        result["unseen"] += counts["unseen"]
        result["new_since_last_visit"] += counts["new"]
    return result


def forget_matched_reads(*user_ids) -> None:
    """Delete the read state of every row matched for the users."""
    MatchedNotificationSeen.objects.filter(user_id__in=user_ids).delete()


def forget_all_matched_reads(sender, key, **kwargs) -> None:
    """Delete every user's read state of matched rows once matching is off.

    Receives ``setting_updated``, sent by every write of a setting and by
    ``override_config`` in tests. The latter sends no ``changed`` and no old
    value, so the setting is read as it now is rather than compared: off is
    off, and while it was off no read state could be recorded.
    """
    if key == "NOTIFICATIONS_MATCH_BY_ADDRESS" and not is_enabled():
        MatchedNotificationSeen.objects.all().delete()
