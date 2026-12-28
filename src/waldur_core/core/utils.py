import calendar
import contextlib
import contextvars
import datetime
import functools
import importlib
import ipaddress
import logging
import os
import re
import socket
import time
import unicodedata
import uuid
import warnings
from collections.abc import Callable
from decimal import Decimal
from email.utils import make_msgid
from itertools import groupby
from typing import TYPE_CHECKING, cast
from urllib.parse import urlsplit

import jwt
import requests
import textile
from dateutil.relativedelta import relativedelta
from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.mail.utils import DNS_NAME
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import CharField, F, Func, Subquery, Value
from django.db.models.fields import PositiveIntegerField
from django.db.models.sql.query import (
    # Internal Django query helper not exported in django-stubs.
    get_order_dir,  # ty: ignore[missing-module-member]
)
from django.http import HttpRequest, QueryDict
from django.template import Context
from django.template.loader import get_template, render_to_string
from django.urls import resolve
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.html import escape
from django.utils.translation import gettext_lazy
from rest_framework.fields import BooleanField
from rest_framework.serializers import ValidationError
from rest_framework.settings import api_settings
from urllib3 import exceptions

from waldur_core.core import hooks as core_hooks
from waldur_core.core.clean_html import clean_rendered_html
from waldur_core.core.settings_groups import PatSettings, SessionSettings, SiteSettings

if TYPE_CHECKING:
    from django.template.backends.django import Template as DjangoTemplate

logger = logging.getLogger(__name__)


def datetime_to_timestamp(datetime):
    return int(time.mktime(datetime.timetuple()))


def timestamp_to_datetime(timestamp, replace_tz=True):
    dt = datetime.datetime.fromtimestamp(int(timestamp))
    if replace_tz:
        dt = dt.replace(tzinfo=timezone.get_current_timezone())
    return dt


def utc_today() -> datetime.date:
    """Current calendar date in UTC, independent of Django's active TIME_ZONE."""
    return timezone.now().astimezone(datetime.UTC).date()


def date_to_utc_ms(day: datetime.date) -> int:
    """Epoch milliseconds at UTC midnight for ``day``."""
    moment = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.UTC)
    return int(moment.timestamp() * 1000)


def date_range(start: datetime.date, end: datetime.date) -> list[datetime.date]:
    """Every calendar date from ``start`` through ``end``, inclusive."""
    return [start + datetime.timedelta(days=n) for n in range((end - start).days + 1)]


def calculate_duration_months(start_date, end_date):
    """Calculate duration in whole months, rounding up partial months.

    Used by prepaid billing, cost estimation, and the site agent.
    A partial month at the end counts as a full month.
    """
    delta = relativedelta(end_date, start_date)
    months = delta.years * 12 + delta.months
    if delta.days > 0:
        months += 1
    return max(1, months)


def calendar_months(start_date, end_date) -> Decimal:
    """The length of a period in calendar months, a partial month counted as
    the fraction of that month's own days.

    Whole months are counted back from ``end_date`` (the largest ``n`` with
    ``end_date - n months >= start_date``), and the days left at the start are
    divided by the days of the month they fall in, the one that ends at
    ``end_date - n months``: 26 Nov to 3 Jul is 7 months and 7 of the 30 days
    from 3 Nov to 3 Dec. An exact number of months is a whole number, whatever
    the months' lengths, except at clamped month ends, which cut both ways: 31
    Jan to 28 Feb is 28/31 (counted back from 28 Feb, the month starts on 28
    Jan), while 28 Feb to 31 Mar is 1 (31 Mar less a month is 28 Feb), giving
    the 29-31 Feb days away. So a purchase starting on the 29th-31st into a
    shorter month counts that month's calendar fraction, up to about 10% under
    the whole number: 31 Jan to 28 Feb is 28/31 = 0.903, 31 May to 30 Jun is
    30/31 = 0.9677. Treating it as whole
    would let a renewal followed by a lowering give back more than was paid. A
    period that has ended or not started is 0.

    Counted from the end, a renewal's extension, charged as ``k`` whole months,
    adds ``k`` calendar months to the term, or up to about 0.1 month fewer
    where its end date is clamped to a month end (a term ending on the
    29th-31st): never more, so pricing a change before and after an extension
    cannot give back more than was charged.
    ``calculate_duration_months``, which counts a partial month as a whole one,
    is for validating lengths, not for pricing.
    """
    if not start_date or not end_date or end_date <= start_date:
        return Decimal(0)
    months = (end_date.year - start_date.year) * 12 + (
        end_date.month - start_date.month
    )
    while months > 0 and end_date - relativedelta(months=months) < start_date:
        months -= 1
    while end_date - relativedelta(months=months + 1) >= start_date:
        months += 1
    month_end = end_date - relativedelta(months=months)
    month_start = end_date - relativedelta(months=months + 1)
    leftover = (month_end - start_date).days
    return Decimal(months) + Decimal(leftover) / Decimal((month_end - month_start).days)


def query_param_is_true(request, name):
    """True when the query parameter is one of the values DRF's BooleanField
    reads as true ("true", "1", "yes", "on", ...), in any letter case."""
    return str(request.query_params.get(name, "")).lower() in BooleanField.TRUE_VALUES


def request_object(request) -> dict:
    """The body of ``request``, for code that reads it before a serializer does.

    Valid JSON need not be an object: a list, a string, a number or null would
    fail on ``.get()`` or ``[...]`` and answer 500. Form data passes, as a
    QueryDict is a dict.
    """
    if not isinstance(request.data, dict):
        raise ValidationError(gettext_lazy("Expected an object."))
    return request.data


def month_start(date):
    return timezone.make_aware(
        datetime.datetime(day=1, month=date.month, year=date.year)
    )


def month_end(date):
    days_in_month = calendar.monthrange(date.year, date.month)[1]
    last_day_of_month = datetime.date(
        month=date.month, year=date.year, day=days_in_month
    )
    last_second_of_month = datetime.datetime.combine(
        last_day_of_month, datetime.time.max
    )
    return timezone.make_aware(last_second_of_month, timezone.get_current_timezone())


def pwgen(pw_len=16):
    """Generate a random password with the given length.
    Allowed chars does not have "I" or "O" or letters and
    digits that look similar -- just to avoid confusion.
    """
    return get_random_string(
        pw_len, "abcdefghjkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    )


def serialize_instance(instance):
    """Serialize Django model instance"""
    model_name = str(instance._meta)
    return f"{model_name}:{instance.pk}"


def deserialize_instance(serialized_instance):
    """Deserialize Django model instance"""
    model_name, pk = serialized_instance.split(":")
    model = apps.get_model(model_name)
    return model._default_manager.get(pk=pk)


def serialize_class(cls):
    """Serialize Python class"""
    return f"{cls.__module__}:{cls.__name__}"


def deserialize_class(serilalized_cls):
    """Deserialize Python class"""
    module_name, cls_name = serilalized_cls.split(":")
    module = importlib.import_module(module_name)
    return getattr(module, cls_name)


def clear_url(url):
    """Remove domain and protocol from url"""
    if url.startswith("http"):
        return "/" + url.split("/", 3)[-1]
    return url


def get_model_from_resolve_match(match):
    queryset = match.func.cls.queryset
    if queryset is not None:
        return queryset.model
    else:
        return match.func.cls.model


def instance_from_url(url, user=None):
    """Restore instance from URL"""
    # XXX: This circular dependency will be removed then filter_queryset_for_user
    # will be moved to model manager method
    from waldur_core.core.models import User

    url = clear_url(url)
    match = resolve(url)
    model = get_model_from_resolve_match(match)
    queryset = model.objects.all()
    if user is not None:
        if user.is_staff and model == User:
            queryset = core_hooks.filter_queryset_for_user(User.all_objects.all(), user)
        else:
            queryset = core_hooks.filter_queryset_for_user(model.objects.all(), user)
    return queryset.get(**match.kwargs)


def get_detail_view_name(model):
    if model is NotImplemented:
        raise AttributeError("Cannot get detail view name for not implemented model")

    if hasattr(model, "get_url_name") and callable(model.get_url_name):
        return "%s-detail" % model.get_url_name()

    return "%s-detail" % model.__name__.lower()


def get_fake_context(user=None):
    from waldur_core.core.models import User

    if not user:
        user = User()
    request = type(
        "R", (object,), {"method": "GET", "user": user, "query_params": QueryDict()}
    )
    return {"request": request, "user": user}


def camel_case_to_underscore(name):
    s1 = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub("([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


# A line holding only spaces or tabs, and a run of more than one blank line.
_WHITESPACE_ONLY_LINE = re.compile(r"^[ \t]+$", re.MULTILINE)
_BLANK_LINE_RUN = re.compile(r"\n{3,}")


def format_text(template_name, context):
    """Render a plain-text template (a subject or a message.txt body).

    Template tags on lines of their own, {% if %} and {% for %} above all,
    leave empty or whitespace-only lines behind, so a rendered message could
    carry runs of six or eight blank lines. Whitespace-only lines are emptied
    and a run of blank lines collapsed to one; content lines are kept as they
    are. HTML bodies are rendered separately and are not affected.
    """
    template = cast("DjangoTemplate", get_template(template_name)).template
    text = template.render(Context(context, autoescape=False))
    text = _WHITESPACE_ONLY_LINE.sub("", text)
    text = _BLANK_LINE_RUN.sub("\n\n", text)
    return text.strip()


def find_template_from_registry(app, event_type, template_suffix, variant=None):
    """The template path for an event, optionally one of its variants.

    A notification may declare more than the three templates named after its
    own key — a deployment that presents the same event in different words
    sends a different message, not the same message with conditionals threaded
    through it, but it is still one event and so still one switch. Passing
    ``variant`` selects such an alternative set, and it is honoured only when
    the notification actually declares it, so a typo resolves to nothing rather
    than to a template belonging to something else.
    """
    app_dict = core_hooks.get_notifications().get(app)
    if not app_dict:
        return None
    for section in app_dict:
        if event_type == section.get("path"):
            if not variant:
                return f"{app}/{event_type}_{template_suffix}"
            # Declared paths are relative to their section, as everywhere else
            # in the registry; the app prefix is added where a path is used.
            path = f"{variant}_{template_suffix}"
            declared = {tpl["path"] for tpl in section.get("templates", [])}
            if path in declared:
                return f"{app}/{path}"
            logger.warning(
                "Notification '%s.%s' does not declare template '%s'; "
                "falling back to its own.",
                app,
                event_type,
                f"{app}/{path}",
            )
            return f"{app}/{event_type}_{template_suffix}"


def build_email(
    subject: str,
    body: str,
    to: list[str] | tuple[str, ...],
    from_email: str | None = None,
    html_message: str | None = None,
    filename: str | None = None,
    attachment: str | bytes | None = None,
    content_type: str = "text/plain",
    bcc: list[str] | None = None,
    reply_to: str | None = None,
    connection=None,
    headers: dict[str, str] | None = None,
    cc: list[str] | None = None,
    attachments: list[tuple[str, bytes, str]] | None = None,
) -> EmailMultiAlternatives:
    """The message ``send_mail`` sends, footer included, without sending it.

    A caller that must keep a message under a size limit measures this.
    """
    from_email = from_email or settings.DEFAULT_FROM_EMAIL
    reply_to = reply_to or settings.DEFAULT_REPLY_TO_EMAIL
    email = EmailMultiAlternatives(
        subject=subject,
        body=body,
        to=to,
        from_email=from_email,
        cc=cc or None,
        bcc=bcc,
        reply_to=[reply_to],
        connection=connection,
        headers=headers,
    )

    site_settings = SiteSettings.load()
    footer_text = site_settings.common_footer_text
    footer_html = site_settings.common_footer_html
    if footer_text != "" or footer_html != "":
        email.body += f"\n\n{footer_text}"

        if html_message:
            email.attach_alternative(f"{html_message}\n\n{footer_html}", "text/html")

    elif html_message:
        email.attach_alternative(html_message, "text/html")

    if filename:
        email.attach(filename, attachment, content_type)
    for name, content, mimetype in attachments or []:
        email.attach(name, content, mimetype)
    return email


# What the email log keeps in place of a secret the mail carried.
REDACTED = "[removed]"

# The paths of the links that carry a secret, and the phrase before a
# generated password: what the email log held before such mails were logged
# redacted. A logged mail containing any of them, or REDACTED, may have
# carried a secret. The migration that cleaned the old rows (logging 0034)
# keeps its own copy, as migrations do.
SECRET_LINK_PATHS = (
    "invitation/",
    "invitation_approve/",
    "invitation_reject/",
    "user_email_change/",
    "reviewer-invitation/",
    "chat-email/unsubscribe/",
    "support/feedback/?token=",
)
SECRET_MARKERS = (REDACTED, *SECRET_LINK_PATHS, "Your password is ")


ASCII_UPPERCASE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
ASCII_LOWERCASE = "abcdefghijklmnopqrstuvwxyz"
_ASCII_LOWER = str.maketrans(ASCII_UPPERCASE, ASCII_LOWERCASE)


def fold_address_case(address: str) -> str:
    """``address`` with A-Z lower-cased and every other character kept.

    Unicode case mapping folds some characters into ASCII (the Kelvin sign
    U+212A lowers to ``k``), and Python and the database do not fold alike,
    so two different addresses could compare equal on one side only. Only
    ASCII letters are folded, the same way in Python and in SQL
    (``translate(x, ASCII_UPPERCASE, ASCII_LOWERCASE)``).
    """
    return (address or "").translate(_ASCII_LOWER)


def fold_address_case_sql(field: str) -> Func:
    """``field`` folded in SQL exactly as ``fold_address_case`` folds in
    Python: ``translate()`` lower-cases A-Z and keeps every other character,
    whatever the database's collation makes of ``UPPER()``."""
    return Func(
        F(field),
        Value(ASCII_UPPERCASE),
        Value(ASCII_LOWERCASE),
        function="translate",
        output_field=CharField(),
    )


# Shorter values are left alone: a secret is a password, a token or a link
# carrying one, and replacing a short word everywhere would garble the copy.
MIN_SECRET_LENGTH = 8

# In a list of dicts such as a rating scale's links, only these keys are
# secret; the labels beside them are not.
_SECRET_KEY = re.compile(r"link|token|password|url", re.IGNORECASE)


def _secret_strings(value):
    if isinstance(value, str):
        if len(value) >= MIN_SECRET_LENGTH:
            yield value
    elif isinstance(value, uuid.UUID):
        # Both spellings: StringUUID prints as hex, a template may print the
        # hyphenated form.
        yield value.hex
        yield str(uuid.UUID(int=value.int))
    elif isinstance(getattr(value, "uuid", None), uuid.UUID):
        # An object whose uuid is the secret: an invitation, a change request.
        yield from _secret_strings(value.uuid)
    elif isinstance(value, dict):
        for key, item in value.items():
            if _SECRET_KEY.search(str(key)):
                yield from _secret_strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _secret_strings(item)


def notification_secrets(app, event_type, context) -> list[str]:
    """The values in ``context`` of the fields the notification marks secret
    (``SECRET`` in the registry): what the email log must not keep."""
    for section in core_hooks.get_notifications().get(app) or []:
        if section.get("path") == event_type:
            return list(
                {
                    secret
                    for name in section.get("secret_fields", [])
                    for secret in _secret_strings((context or {}).get(name))
                }
            )
    return []


def redact(text: str, secrets) -> str:
    """``text`` with every value in ``secrets`` replaced by ``REDACTED``,
    longest first, so a link is removed whole before a token inside it."""
    for secret in sorted(secrets or [], key=len, reverse=True):
        text = text.replace(secret, REDACTED)
    return text


def send_mail(
    subject: str,
    body: str,
    to: list[str] | tuple[str, ...],
    from_email: str | None = None,
    html_message: str | None = None,
    filename: str | None = None,
    attachment: str | bytes | None = None,
    content_type: str = "text/plain",
    bcc: list[str] | None = None,
    reply_to: str | None = None,
    fail_silently: bool = False,
    connection=None,
    headers: dict[str, str] | None = None,
    cc: list[str] | None = None,
    attachments: list[tuple[str, bytes, str]] | None = None,
    log_redactions: list[str] | None = None,
    on_logged: Callable[[object, str], None] | None = None,
) -> int:
    """Send one message.

    :param headers: extra message headers, e.g. the ``Message-ID`` /
        ``In-Reply-To`` / ``References`` trio that lets a mail client group
        several notifications about the same object into one thread.
    :param cc: addresses copied on the message, seen by every recipient.
    :param attachments: ``(filename, content, mimetype)`` of each file to
        attach, besides the single ``filename``/``attachment``.
    :param log_redactions: secrets the message carries -- a password, a token,
        a link with one -- which the email log keeps as ``REDACTED``. The
        message itself goes out unchanged.
    :param on_logged: called as ``on_logged(email_log, message_id)`` once the
        message is handed to the mail server and logged, with the
        ``EmailLog`` row written for it and the message's ``Message-ID``.
    """
    from waldur_core.logging.models import EmailLog

    email = build_email(
        subject,
        body,
        to,
        from_email=from_email,
        html_message=html_message,
        filename=filename,
        attachment=attachment,
        content_type=content_type,
        bcc=bcc,
        reply_to=reply_to,
        connection=connection,
        headers=headers,
        cc=cc,
        attachments=attachments,
    )
    # The Message-ID Django would make while sending, made here so that it is
    # known: a later bounce names it. A caller's own is kept. The headers are
    # copied, not changed in place: a caller may share them between messages.
    message_id = next(
        (
            value
            for name, value in email.extra_headers.items()
            if name.lower() == "message-id"
        ),
        None,
    )
    if message_id is None:
        message_id = make_msgid(domain=DNS_NAME)
        email.extra_headers = {**email.extra_headers, "Message-ID": message_id}
    result = email.send(fail_silently=fail_silently)

    # Extend emails with Cc and BCC recipients if provided
    logged_emails = list(to)
    if cc:
        logged_emails.extend(cc)
    if bcc is not None:
        logged_emails.extend(bcc)

    email_log = EmailLog.objects.create(
        subject=redact(subject, log_redactions),
        body=redact(cast(str, email.body), log_redactions),
        emails=logged_emails,
    )
    if on_logged is not None:
        on_logged(email_log, str(message_id))
    return result


def _is_user(recipient) -> bool:
    return isinstance(recipient, get_user_model())


def _address(recipient):
    """What a recipient is mailed at: a user's email, anything else as given."""
    return recipient.email if _is_user(recipient) else recipient


def _mailable(recipient_list) -> list:
    """Recipients without users who have no address: they are not mailed."""
    return [r for r in recipient_list if not (_is_user(r) and not r.email)]


def one_per_address(recipients) -> list:
    """``recipients`` (users or addresses) with one per address, the first
    in the order given, and none without one.

    For a caller that used to mail a set of addresses: accounts that share an
    address still get the mail once. Addresses are compared exactly, as the
    set was, so that the same mails go out as before.
    """
    seen = set()
    result = []
    for recipient in recipients:
        address = _address(recipient)
        key = str(address) if address else ""
        if key and key not in seen:
            seen.add(key)
            result.append(recipient)
    return result


def _unique_recipients(recipient_list) -> list:
    """Recipients without blanks or repeats, compared case-insensitively.

    Recipients are compared by the address they are mailed at: a user's email,
    and the string form of anything else, which is what the mail backend makes
    of a recipient that is not an address string.
    """
    seen = set()
    result = []
    for recipient in recipient_list:
        address = _address(recipient) if recipient else ""
        key = str(address).lower() if address else ""
        if key and key not in seen:
            seen.add(key)
            result.append(recipient)
    return result


def _send_recorded(event_type, subject, text_message, html_message, to, **kwargs):
    """Send one message to the addresses in ``to``; ``(sent, email_log,
    message_id)`` of the attempt. A failure is logged, not raised."""
    logged = {}

    def on_logged(email_log, message_id):
        logged["email_log"] = email_log
        logged["message_id"] = message_id

    try:
        send_mail(
            subject,
            text_message,
            to=to,
            html_message=html_message,
            on_logged=on_logged,
            **kwargs,
        )
    except Exception:
        logger.exception(f"Failed to send {event_type} notification to {to}")
        return False, None, ""
    return True, logged.get("email_log"), logged.get("message_id", "")


def split_cc(to, cc):
    """``(to, cc)`` without blanks or repeats, compared case-insensitively:
    an address in To is not copied again, and with nobody in To the copied
    addresses are addressed instead. Users are compared by their email."""
    to = _unique_recipients(to)
    addressed = {str(_address(r)).lower() for r in to}
    cc = [
        r
        for r in _unique_recipients(cc or [])
        if str(_address(r)).lower() not in addressed
    ]
    if not to:
        return cc, []
    return to, cc


_captured_deliveries: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "captured_notification_deliveries", default=None
)


@contextlib.contextmanager
def capture_notification_deliveries():
    """Collect the per-recipient records (``NotificationDelivery``) that
    ``broadcast_mail`` writes inside the block, whatever their status, so a
    caller can tie each to what the mail was about. They are written in bulk,
    without signals, so this is the only way to learn which rows a send
    wrote."""
    bucket: list = []
    token = _captured_deliveries.set(bucket)
    try:
        yield bucket
    finally:
        _captured_deliveries.reset(token)


def _record_deliveries(
    notification_key,
    recipients,
    status,
    content,
    secrets,
    scope=None,
    email_log=None,
    message_id="",
):
    """Write the per-recipient record of a notification: one row per
    recipient, with its user where the recipient is one, and the subject and
    bodies without the notification's secrets."""
    recipients = [r for r in recipients if r and _address(r)]
    if not recipients:
        return
    delivery_model = apps.get_model("logging", "NotificationDelivery")
    subject, text_message, html_message = content
    # In HTML a link's "&" is written "&amp;": both spellings go.
    html_secrets = set(secrets or []) | {escape(secret) for secret in secrets or []}
    scope_type = object_id = None
    if scope is not None and isinstance(scope.pk, int):
        content_types = apps.get_model("contenttypes", "ContentType").objects
        scope_type = content_types.get_for_model(scope)
        object_id = scope.pk
    subject, text_message, html_message = (
        subject or "",
        text_message or "",
        html_message or "",
    )
    stored = {
        "subject": redact(subject, secrets),
        "body_text": redact(text_message, secrets),
        "body_html": redact(html_message, html_secrets),
    }
    # Every row of a call has the same content, so one value holds for all:
    # whether a secret was there to remove, not merely whether the
    # notification has one.
    redacted = bool(secrets) and stored != {
        "subject": subject,
        "body_text": text_message,
        "body_html": html_message,
    }
    stored["subject"] = stored["subject"][:255]
    written = delivery_model.objects.bulk_create(
        [
            delivery_model(
                user=recipient if _is_user(recipient) else None,
                email=str(_address(recipient))[:320],
                notification_key=notification_key,
                content_type=scope_type,
                object_id=object_id,
                email_log=email_log,
                message_id=(message_id or "")[:255],
                status=status,
                redacted=redacted,
                **stored,
            )
            for recipient in recipients
        ]
    )
    bucket = _captured_deliveries.get()
    if bucket is not None:
        bucket.extend(written)


def render_mail(app, event_type, context, template_variant=None):
    """``(subject, text, html)`` of a notification as ``broadcast_mail``
    renders it: the deployment's own templates where it has them."""
    subject = format_text(
        find_template_from_registry(app, event_type, "subject.txt", template_variant),
        context,
    )
    text_message = format_text(
        find_template_from_registry(app, event_type, "message.txt", template_variant),
        context,
    )
    html_message = render_to_string(
        find_template_from_registry(app, event_type, "message.html", template_variant),
        context,
    )
    return subject, text_message, html_message


def notification_enabled(app, event_type) -> bool | None:
    """Whether ``broadcast_mail`` sends the notification at all: None when it
    is not registered, False when it is switched off."""
    from .models import Notification

    notification = Notification.objects.filter(key=f"{app}.{event_type}").first()
    return None if notification is None else notification.enabled


def broadcast_mail(
    app,
    event_type,
    context,
    recipient_list,
    filename=None,
    attachment=None,
    content_type="text/plain",
    bcc=None,
    template_variant=None,
    headers=None,
    single_message=False,
    cc=None,
    rendered=None,
    attachments=None,
    scope=None,
    switched_off_by=None,
):
    """
    Shorthand to format email message from template file and sent it to all recipients.

    It is assumed that there are 3 templates available for event type in application.
    For example, if app is 'users' and event_type is 'invitation_rejected', then there should be 3 files:

    1) users/invitation_rejected_subject.txt is template for email subject
    2) users/invitation_rejected_message.txt is template for email body as text
    3) users/invitation_rejected_message.html is template for email body as HTML

    By default, built-in Django send_mail is used, all members
    of the recipient list will see the other recipients in the 'To' field.
    Contrary to this, we're using explicit loop in order to ensure that
    recipients would NOT see the other recipients.

    Every recipient of a registered notification gets a row in the
    per-recipient record (``NotificationDelivery``), whatever the outcome:
    ``sent``, ``failed``, or ``disabled`` when the notification is switched
    off on this site -- it is then rendered and recorded, and not sent. A
    ``User`` recipient is recorded with the user, who reads the row in the
    portal; a bare address is recorded without one.

    :param app: prefix for template filename.
    :param event_type: postfix for template filename.
    :param context: dictionary passed to the template for rendering.
    :param recipient_list: recipients, each an email address or a ``User``.
        A user is mailed at their email; one without an email is skipped.
    :param filename: name of the attached file
    :param attachment: content of attachment
    :param content_type: the content type of attachment
    :param bcc: list of emails for sending as bcc
    :param template_variant: alternative template set declared by the same
        notification, used where a deployment words the same event differently.
        The notification, and therefore the operator's on/off switch, is still
        the one named by ``event_type``.
    :param headers: extra message headers passed on to every recipient's copy.
    :param single_message: send one message with every recipient in To, so
        each sees who else received it, instead of a private copy each. Each
        mailbox is addressed once, compared case-insensitively.
    :param cc: addresses or users copied on the message. Implies
        ``single_message``; an address already in To is not copied again
        (``split_cc``).
    :param attachments: ``(filename, content, mimetype)`` of each file to
        attach, as ``send_mail`` takes them.
    :param rendered: ``(subject, text, html)`` worded by the caller -- a
        call's own wording of the mail -- instead of the templates; the
        notification's switch still decides whether it is sent.
    :param scope: the object the notification is about, kept on the
        per-recipient record.
    :param switched_off_by: who switched the notification off within the
        site, such as "call X", or None. It is then recorded and not sent, as
        one switched off for the whole site is.
    :returns: the addresses the mail was handed to the mail server for,
        copied ones included; a ``User`` recipient as its email. Sending is
        isolated per recipient and failures are only logged, so a caller that
        records who was told must record these, not ``recipient_list``. Empty
        when the notification is unregistered or disabled. A bounce after the
        server accepted the mail is not seen here.
    """
    from .models import Notification

    notification_key = f"{app}.{event_type}"
    try:
        notification = Notification.objects.get(key=notification_key)
    except Notification.DoesNotExist:
        # Both this branch and the disabled one below drop the mail. Say so:
        # without a log line an operator cannot tell a notification that is
        # switched off from one that is broken, since either way the only
        # symptom is that no mail arrives.
        logger.warning(
            "Notification '%s' is not registered, so no %s mail was sent to %s "
            "recipient(s). Run the load_notifications command to register it.",
            notification_key,
            event_type,
            len(recipient_list),
        )
        return []

    if single_message or cc:
        to, copied = split_cc(recipient_list, cc)
    else:
        to, copied = _mailable(recipient_list), []

    try:
        if rendered is not None:
            content = tuple(rendered)
        else:
            content = render_mail(app, event_type, context, template_variant)
    except Exception:
        if notification.enabled and not switched_off_by:
            raise
        # Nothing is sent either way; a broken template of a switched-off
        # notification costs its record, not the caller.
        logger.warning(
            "Notification '%s' is disabled and could not be rendered for the "
            "per-recipient record.",
            notification_key,
        )
        return []
    subject, text_message, html_message = content
    # A call's own wording (``rendered``) prints the same values, so the
    # context's secrets are removed from it as well.
    secrets = notification_secrets(app, event_type, context)
    statuses = apps.get_model("logging", "NotificationDelivery").Status

    def record(recipients, status, email_log=None, message_id=""):
        # The record never costs a mail: a failed write is logged, and in a
        # savepoint so that a caller's transaction survives it.
        try:
            with transaction.atomic():
                _record_deliveries(
                    notification_key,
                    recipients,
                    status,
                    content,
                    secrets,
                    scope=scope,
                    email_log=email_log,
                    message_id=message_id,
                )
        except Exception:
            logger.exception(
                "Could not record notification '%s' for %s recipient(s).",
                notification_key,
                len(recipients),
            )

    if not notification.enabled:
        logger.info(
            "Notification '%s' is disabled, so no %s mail was sent to %s "
            "recipient(s). Enable it under Administration -> Notifications, or "
            "in the notifications file loaded by the load_notifications command.",
            notification_key,
            event_type,
            len(recipient_list),
        )
        record(to + copied, statuses.DISABLED)
        return []

    if switched_off_by:
        logger.info(
            "Notification '%s' is switched off by %s, so no %s mail was sent to "
            "%s recipient(s).",
            notification_key,
            switched_off_by,
            event_type,
            len(recipient_list),
        )
        record(to + copied, statuses.DISABLED)
        return []

    if single_message or cc:
        if not to:
            return []
        logger.info(
            f"About to send {event_type} notification to {[_address(r) for r in to]} "
            "in one message"
        )
        sent, email_log, message_id = _send_recorded(
            event_type,
            subject,
            text_message,
            html_message,
            [_address(r) for r in to],
            cc=[_address(r) for r in copied] or None,
            filename=filename,
            attachment=attachment,
            content_type=content_type,
            bcc=bcc,
            headers=headers,
            attachments=attachments,
            log_redactions=secrets,
        )
        record(
            to + copied,
            statuses.SENT if sent else statuses.FAILED,
            email_log=email_log,
            message_id=message_id,
        )
        return [_address(r) for r in to + copied] if sent else []

    # One shared SMTP connection for the whole batch (a fresh connection
    # per recipient can trip relay rate limits), and per-recipient error
    # isolation so one undeliverable address cannot block the rest.
    sent_to = []
    connection = get_connection()
    try:
        try:
            connection.open()
        except Exception:
            # Nobody is reached: each is recorded as failed, and the caller
            # sees the error as before.
            record(to, statuses.FAILED)
            raise
        for recipient in to:
            address = _address(recipient)
            logger.info(f"About to send {event_type} notification to {address}")
            sent, email_log, message_id = _send_recorded(
                event_type,
                subject,
                text_message,
                html_message,
                [address],
                filename=filename,
                attachment=attachment,
                content_type=content_type,
                bcc=bcc,
                connection=connection,
                headers=headers,
                attachments=attachments,
                log_redactions=secrets,
            )
            record(
                [recipient],
                statuses.SENT if sent else statuses.FAILED,
                email_log=email_log,
                message_id=message_id,
            )
            if sent:
                sent_to.append(address)
    finally:
        connection.close()
    return sent_to


def get_ordering(request):
    """
    Extract ordering from HTTP request.
    """
    return request.query_params.get(api_settings.ORDERING_PARAM)


def order_with_nulls(queryset, field):
    """
    If sorting order is ascending, then NULL values come first,
    if sorting order is descending, then NULL values come last.
    """
    col, order = get_order_dir(field)
    descending = True if order == "DESC" else False

    if descending:
        return queryset.order_by(F(col).desc(nulls_last=True))
    else:
        return queryset.order_by(F(col).asc(nulls_first=True))


def validate_uuid(value):
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValidationError("Invalid UUID format")


def is_uuid_like(val):
    """
    Check if value looks like a valid UUID.
    """
    if isinstance(val, uuid.UUID):
        return True
    try:
        uuid.UUID(val)
    except (TypeError, ValueError, AttributeError):
        return False
    else:
        return True


def chunks(xs, n):
    """
    Split list to evenly sized chunks

    >> chunks(range(10), 4)
    [[0, 1, 2, 3], [4, 5, 6, 7], [8, 9]]

    :param xs: arbitrary list
    :param n: chunk size
    :return: list of lists
    """
    return [xs[i : i + n] for i in range(0, len(xs), n)]


def create_batch_fetcher(fetcher):
    """
    Decorator to simplify code for chunked fetching.
    It fetches resources from backend API in evenly sized chunks.
    It is needed in order to avoid too long HTTP request error.
    Essentially, it gives the same result as fetcher(items) but does not throw an error.

    :param fetcher: fetcher: function which accepts list of items and returns list of results,
    for example, list of UUIDs and returns list of projects with given UUIDs
    :return: function with the same signature as fetcher
    """

    @functools.wraps(fetcher)
    def wrapped(items):
        """
        :param items: list of items for request, for example, list of UUIDs
        :return: merged list of results
        """
        result = []
        for chunk in chunks(items, settings.WALDUR_CORE["HTTP_CHUNK_SIZE"]):
            result.extend(fetcher(chunk))
        return result

    return wrapped


class DryRunCommand(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Don't make any changes, instead show what objects would be created.",
        )


def decode_jwt_token(encoded_data, api_secret_code=None):
    """
    Decode JWT token string to Python dictionary.
    :param encoded_data: JWT token string with encoded and signed data.
    :param api_secret_code: optional string, application secret key is used by default.
    :return: Dictionary with payload.
    """
    if api_secret_code is None:
        api_secret_code = settings.SECRET_KEY
    return jwt.decode(encoded_data, api_secret_code, algorithms=["HS256"])


def get_api_token_max_lifetime() -> int | None:
    """The longest API token lifetime, in seconds, a non-staff user may have;
    None when there is no limit."""
    minutes = SessionSettings.load().api_token_max_lifetime_minutes
    return minutes * 60 if minutes > 0 else None


def normalize_unicode(data):
    return unicodedata.normalize("NFKD", data).encode("ascii", "ignore").decode("utf8")


UNIT_PATTERN = re.compile(r"(\d+)([KMGTP]?)")

UNITS = {
    "K": 2**10,
    "M": 2**20,
    "G": 2**30,
    "T": 2**40,
}


def parse_int(value):
    """
    Convert 5K to 5000.
    """
    match = re.match(UNIT_PATTERN, value)
    if not match:
        return 0
    value = int(match.group(1))
    unit = match.group(2)
    if unit:
        factor = UNITS[unit]
    else:
        factor = 1
    return factor * value


class QuietSession(requests.Session):
    """Session class that suppresses warning about unsafe TLS sessions and clogging the logs.
    Inspired by: https://github.com/kennethreitz/requests/issues/2214#issuecomment-110366218
    """

    def request(self, *args, **kwargs):
        if not kwargs.get("verify", self.verify):
            with warnings.catch_warnings():
                if hasattr(
                    exceptions, "InsecurePlatformWarning"
                ):  # urllib3 1.10 and lower does not have this warning
                    warnings.simplefilter("ignore", exceptions.InsecurePlatformWarning)
                warnings.simplefilter("ignore", exceptions.InsecureRequestWarning)
                return super().request(*args, **kwargs)
        else:
            return super().request(*args, **kwargs)


def format_homeport_link(format_str="", **kwargs):
    # HOMEPORT_URL is typed in by an operator, with or without the trailing
    # slash, and some paths start with one: glued together as they are, the
    # link lost its slash or got two.
    link = SiteSettings.load().homeport_url.rstrip("/") + "/" + format_str.lstrip("/")
    return link.format(**kwargs)


# Usernames of special accounts acting on behalf of the system rather than
# a real person. Their email is SITE_EMAIL, so user-facing notifications
# addressed to them must be skipped.
ROBOT_USERNAMES = ("system_robot", "openportal_robot")


def is_robot_user(user) -> bool:
    return user.username in ROBOT_USERNAMES


def get_system_robot():
    from waldur_core.core import models

    # make sure that system_robot is always active and staff
    robot_user, created = models.User.all_objects.get_or_create(
        username="system_robot", defaults={"is_staff": True, "is_active": True}
    )

    if created:
        robot_user.set_unusable_password()
        robot_user.description = (
            "Special user used for performing actions on behalf of a system."
        )
        robot_user.first_name = "System"
        robot_user.last_name = "Robot"
        robot_user.save()
    return robot_user


def get_ip_address(request: HttpRequest) -> str | None:
    """The client address as the trusted proxies in front of Waldur report it.

    The one resolver for every use of the client address: network
    restrictions, personal access token ACLs and the audit trail. Per-address
    limits key on get_rate_limit_address, which adds a fallback for when the
    address cannot be determined. See resolve_client_ip.
    """
    return resolve_client_ip(
        request.META.get("HTTP_X_FORWARDED_FOR"), request.META.get("REMOTE_ADDR")
    )


def get_rate_limit_address(request: HttpRequest) -> str | None:
    """The address to count a request under in a per-address limit.

    The client address when it can be determined. Otherwise the connection's
    own address, so the request still lands in a bucket, if a shared one,
    rather than escaping the limit. Never use it to grant access: that
    fallback is usually a proxy, and an allowlist may cover it.
    """
    return get_ip_address(request) or _peer_address(request.META.get("REMOTE_ADDR"))


def trusted_proxy_count() -> int:
    # An override read from the environment arrives as a string.
    try:
        return int(settings.WALDUR_CORE.get("TRUSTED_PROXY_COUNT", 1))
    except (TypeError, ValueError):
        return 1


_UNRESOLVED_WARNING_INTERVAL = 60
_last_unresolved_warning = 0.0


def _warn_unresolved(forwarded_for: str, count: int) -> None:
    # Once a minute per process: a client can send this header on every
    # request, and a misconfigured proxy count would make every request do it.
    global _last_unresolved_warning
    now = time.monotonic()
    if now - _last_unresolved_warning < _UNRESOLVED_WARNING_INTERVAL:
        return
    _last_unresolved_warning = now
    logger.warning(
        "No client address in X-Forwarded-For %r at %d places from the right "
        "(TRUSTED_PROXY_COUNT). Network restrictions refuse such requests; "
        "check the count against the proxies in front of Waldur.",
        forwarded_for[:200],
        count,
    )


def _peer_address(remote_addr: str | None) -> str | None:
    return _without_scope(normalize_ip_address(remote_addr))


def resolve_client_ip(forwarded_for: str | None, remote_addr: str | None) -> str | None:
    """The client address, from X-Forwarded-For and the connection's peer.

    X-Forwarded-For lists the address each proxy saw, and a client can put
    anything at its start, which proxies that append to the header keep. The
    entry the outermost trusted proxy added is TRUSTED_PROXY_COUNT places from
    the right, as for NUM_PROXIES in Django REST framework. Without the header,
    or with a count of 0, the connection's own address is the client.

    With the header present, a list too short for the count, or an entry there
    that is not an address, gives None rather than the connection's address:
    that address is then a proxy, and an allowlist covering the proxies'
    network must not admit the request.

    Always a normalised address, or None: the result is stored in inet
    columns, used in cache keys and interpolated into event messages. Callers
    enforcing a restriction must treat None as outside every allowed network.

    Shared by every entry point (REST, the MCP server) so a request is judged
    by the same address whichever one it reaches. Repeated header lines must
    be joined with commas first, in the order received, as WSGI servers do.
    """
    count = trusted_proxy_count()
    if count <= 0 or not forwarded_for or not forwarded_for.strip():
        return _peer_address(remote_addr)
    hops = forwarded_for.split(",")
    address = None
    if len(hops) >= count:
        address = _without_scope(normalize_ip_address(hops[-count].strip()))
    if address is None:
        _warn_unresolved(forwarded_for, count)
    return address


def _without_scope(address: str | None) -> str | None:
    # An IPv6 zone ("%eth0") is text the client chose, not part of its address.
    return address.split("%", 1)[0] if address else address


def _strip_port(value: str) -> str:
    """Drop a ``host:port`` suffix, leaving a bare address.

    Azure Application Gateway writes ``1.2.3.4:5678`` into X-Forwarded-For, and
    under fail-closed enforcement an unparseable hop denies a valid token. Only
    the two unambiguous forms are stripped: a bracketed IPv6 literal, and a
    single-colon IPv4 pair — a bare IPv6 address is itself full of colons, so
    the colon count is what stops us truncating one into garbage. A non-numeric
    port is left in place so the address fails to parse rather than being
    silently accepted.
    """
    if value.startswith("["):
        host, separator, port = value.partition("]:")
        if separator and port.isdigit():
            return host[1:]
        return value
    if value.count(":") == 1:
        host, _, port = value.partition(":")
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return value
        if port.isdigit():
            return host
    return value


def _normalize_ip(
    value: str | None,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse an address, unwrapping IPv4-mapped IPv6, or return None.

    A dual-stack listener reports IPv4 clients as ``::ffff:203.0.113.5``.
    Unwrapping means such a client matches an IPv4 ACL entry and gets logged
    under its real address, instead of being denied on a version mismatch.
    """
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(_strip_port(value))
    except ValueError:
        return None
    if addr.version == 6 and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr


def ip_in_networks(address: str | None, networks: list[str]) -> bool:
    """Return True when ``address`` falls inside any of ``networks``.

    Malformed input never matches — this backs an allowlist, so anything we
    cannot parse must not be treated as permitted.
    """
    if not address or not networks:
        return False
    addr = _normalize_ip(address)
    if addr is None:
        return False
    for entry in networks:
        try:
            if addr in ipaddress.ip_network(entry, strict=False):
                return True
        except ValueError:
            continue
    return False


def network_acl_widens(current: list[str], new: list[str]) -> bool:
    """Return True when replacing the allowlist ``current`` with ``new`` lets
    in an address that ``current`` kept out.

    An empty list keeps nothing out, as in ``ip_in_networks``. Otherwise each
    network of ``new`` must lie inside one network of ``current`` of the same
    address family: an IPv6 network never counts as inside an IPv4 one, even
    one that maps IPv4 addresses. Networks that only together cover a new one
    do not count, so merging two adjacent networks into one widens. An entry
    of ``current`` that does not parse admits nothing; one of ``new`` that does
    not parse widens.
    """
    if not current:
        return False
    if not new:
        return True
    allowed = []
    for entry in current:
        try:
            allowed.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            continue
    for entry in new:
        try:
            network = ipaddress.ip_network(entry, strict=False)
        except ValueError:
            return True
        if not any(
            # The comparison of versions leaves two networks of one class.
            network.version == outer.version and network.subnet_of(outer)  # ty: ignore[invalid-argument-type]
            for outer in allowed
        ):
            return True
    return False


def can_use_personal_access_tokens(user) -> bool:
    """Whether ``user`` may create and authenticate with personal access tokens.

    PAT_ENABLED gives them to every user; while it is off, only users with the
    can_use_personal_access_tokens flag have them. Staff are not special-cased.
    """
    return PatSettings.load().enabled or user.can_use_personal_access_tokens


def normalize_ip_address(value: str | None) -> str | None:
    """Canonical string form of an IP address, or None if it does not parse.

    Unwraps IPv4-mapped IPv6 and strips a ``host:port`` suffix, so the
    ingress-provided address is stored and logged in one canonical form.
    Anything unparseable becomes None — callers treat that as "no address"
    and, for a security control, fail closed. Keeping the value clean also
    matters because it flows on into event-message ``.format()`` templates,
    cache keys and ``last_used_ip`` (an inet column) unescaped.
    """
    address = _normalize_ip(value)
    return str(address) if address is not None else None


def merge_access_subnets(inet_values):
    """Collapse CIDR strings into the minimal list of networks.

    Adjacent or overlapping networks are merged (per IP version) using
    ``ipaddress.collapse_addresses``. Invalid or null values are skipped.
    Returns a list of ``ip_network`` objects sorted by version and address.
    """
    networks = []
    for value in inet_values:
        if value is None:
            continue
        try:
            networks.append(ipaddress.ip_network(value))
        except ValueError:
            continue

    networks.sort(key=lambda n: (n.version, n.network_address))

    merged = []
    for _version, version_networks in groupby(networks, key=lambda n: n.version):
        merged.extend(ipaddress.collapse_addresses(list(version_networks)))
    return merged


def validate_access_subnet_for_user(value, user):
    """Normalise and validate an access-subnet CIDR for the acting user.

    Non-staff users may only enter a single host, so a bare address is widened
    to ``/32`` (``/128`` for IPv6) and anything wider is rejected: these lists
    are how a consumer grants itself access, and an unbounded mask would let it
    open far more than intended. Staff may enter any width except ``/0``, which
    matches every address and would silently neutralise every restriction built
    on these entries.

    Networks with host bits set are rejected rather than silently masked —
    quietly turning ``203.0.113.5/24`` into ``203.0.113.0/24`` would grant a
    whole range where a single host was written.

    Returns the normalised CIDR string.
    """
    try:
        network = ipaddress.ip_network(str(value), strict=True)
    except ValueError as e:
        raise ValidationError(str(e))

    if network.prefixlen == 0:
        raise ValidationError("A /0 mask is not allowed: it matches every address.")

    if not user.is_staff and network.prefixlen != network.max_prefixlen:
        raise ValidationError(
            "Only a single IP address (/%s) is allowed." % network.max_prefixlen
        )

    return str(network)


def get_user_agent(request):
    return request.META.get("HTTP_USER_AGENT", "")


def get_last_month():
    today = datetime.date.today()
    first = today.replace(day=1)
    return first - datetime.timedelta(days=1)


def get_deployment_type():
    """
    1. If environment variable KUBERNETES_SERVICE_HOST is set - Waldur is running in kubernetes

    2. If file /.dockerenv is set and /etc/resolv.conf has line
    "nameserver 127.0.0.11" - Waldur is running in docker compose

    3. If file /.dockerenv is set, but /etc/resolv.conf does not have line
    "nameserver 127.0.0.11" - Waldur is running in custom docker environment

    4. If file /.dockerenv does not exist - Waldur is running in "other" installation environment
    """
    docker_env_path = "/.dockerenv"
    resolv_path = "/etc/resolv.conf"

    if os.environ.get("KUBERNETES_SERVICE_HOST"):
        return "kubernetes"

    docker_env = os.path.exists(docker_env_path)
    has_line = False

    if os.path.exists(resolv_path):
        with open(resolv_path) as file:
            for line in file:
                if "nameserver 127.0.0.11" in line:
                    has_line = True
                    break

    if docker_env and has_line:
        return "docker compose"

    if docker_env and not has_line:
        return "custom docker environment"

    return "other"


def get_all_subclasses(cls):
    return set(cls.__subclasses__()).union(
        [s for c in cls.__subclasses__() for s in get_all_subclasses(c)]
    )


class SubqueryCount(Subquery):
    # Custom Count function to just perform simple count on any queryset without grouping.
    # Source: https://gist.github.com/bblanchon/9e158058fe360e93b1c5d5ce5310015e
    template = "(SELECT count(*) FROM (%(subquery)s) _count)"
    # Django Subquery allows subclasses to set output_field as a class attribute.
    output_field = PositiveIntegerField()  # ty: ignore[incompatible-mutable-override]


class SubqueryAggregate(Subquery):
    # Set by the subclass, as in Django's Func.
    function: str
    template = '(SELECT %(function)s(_agg."%(column)s") FROM (%(subquery)s) _agg)'

    def __init__(self, queryset, column, output_field=None, **extra):
        if not output_field:
            # infer output_field from field type
            output_field = queryset.model._meta.get_field(column)
        super().__init__(
            queryset, output_field, column=column, function=self.function, **extra
        )


class SubquerySum(SubqueryAggregate):
    function = "SUM"


class LiteralTextile(textile.Textile):
    """Textile without its typographic replacements.

    Textile rewrites ``--`` as an em dash, `` - `` as an en dash, straight
    quotes as curly ones and wraps capitals in spans. Ticket text carries
    slugs, names and values that an agent copies into another system, where
    a changed character is a wrong value, so the HTML keeps the characters
    as written. Stray ``&``, ``<`` and ``>`` are still escaped, as that
    happens alongside the replacements rather than through them.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.glyph_replacers = []


def text2html(value: str):
    """Textile ``value`` as HTML, for a desk or a mail that takes HTML.

    Textile passes raw HTML in its input through, and ``value`` is often text
    a user wrote (an order attribute, a comment), so the output is cleaned to
    the markup textile itself writes.
    """
    return clean_rendered_html(LiteralTextile(html_type="xhtml").parse(value.strip()))


def remove_duplicate_hyphens(text):
    return re.sub("-+", "-", text)


def get_valid_template_paths():
    valid_template_paths = set()
    for section_key, notifications in core_hooks.get_notifications().items():
        for notification in notifications:
            for template in notification.get("templates", []):
                valid_template_paths.add(f"{section_key}/{template['path']}")
    return valid_template_paths


def get_valid_notification_keys():
    valid_keys = set()
    for section_key, notifications in core_hooks.get_notifications().items():
        for notification in notifications:
            valid_keys.add(f"{section_key}.{notification['path']}")
    return valid_keys


# Quarterly date utilities
def get_current_quarter():
    """Get current quarter (1-4) based on current month."""
    return (timezone.now().month - 1) // 3 + 1


def get_current_quarter_start():
    """Get start of current quarter."""
    now = timezone.now()
    quarter = get_current_quarter()
    quarter_start_month = (quarter - 1) * 3 + 1
    return now.replace(
        month=quarter_start_month, day=1, hour=0, minute=0, second=0, microsecond=0
    )


def get_current_quarter_end():
    """Get end of current quarter."""
    now = timezone.now()
    quarter = get_current_quarter()
    quarter_end_month = quarter * 3
    # Get last day of quarter end month
    last_day = calendar.monthrange(now.year, quarter_end_month)[1]
    return now.replace(
        month=quarter_end_month,
        day=last_day,
        hour=23,
        minute=59,
        second=59,
        microsecond=999999,
    )


def get_quarter_start(date):
    """Get start of quarter for given date."""
    quarter = (date.month - 1) // 3 + 1
    quarter_start_month = (quarter - 1) * 3 + 1
    return date.replace(
        month=quarter_start_month, day=1, hour=0, minute=0, second=0, microsecond=0
    )


def get_quarter_end(date):
    """Get end of quarter for given date."""
    quarter = (date.month - 1) // 3 + 1
    quarter_end_month = quarter * 3
    # Get last day of quarter end month
    last_day = calendar.monthrange(date.year, quarter_end_month)[1]
    return date.replace(
        month=quarter_end_month,
        day=last_day,
        hour=23,
        minute=59,
        second=59,
        microsecond=999999,
    )


def get_full_quarters(start, end):
    """Calculate number of full quarters between start and end dates."""
    start_quarter = get_quarter_start(start)
    end_quarter = get_quarter_end(end)

    # Calculate quarters between dates
    quarters = 0
    current = start_quarter
    while current <= end_quarter:
        if current >= start and current <= end:
            quarters += 1
        # Move to next quarter
        if current.month <= 9:
            current = current.replace(month=current.month + 3)
        else:
            current = current.replace(year=current.year + 1, month=current.month - 9)

    return quarters


# Topological sort (Django removed django.utils.topological_sort in 5.0)


class CyclicDependencyError(ValueError):
    pass


def topological_sort_as_sets(dependency_graph):
    """
    Variation of Kahn's algorithm (1962) that returns sets.

    Take a dependency graph as a dictionary of node => dependencies.

    Yield sets of items in topological order, where the first set contains
    all nodes without dependencies, and each following set contains all
    nodes that may depend on the nodes only in the previously yielded sets.
    """
    todo = dependency_graph.copy()
    while todo:
        current = {node for node, deps in todo.items() if not deps}

        if not current:
            raise CyclicDependencyError(
                "Cyclic dependency in graph: {}".format(
                    ", ".join(repr(x) for x in todo.items())
                )
            )

        yield current

        todo = {
            node: (dependencies - current)
            for node, dependencies in todo.items()
            if node not in current
        }


def stable_topological_sort(nodes, dependency_graph):
    result = []
    for layer in topological_sort_as_sets(dependency_graph):
        for node in nodes:
            if node in layer:
                result.append(node)
    return result


def chunked_queryset(queryset, chunk_size=100, max_records=None):
    """Iterate a queryset in client-side chunks using primary-key pagination.

    Avoids server-side cursors (which ``QuerySet.iterator(chunk_size=...)``
    uses on psycopg3) — those break with PgBouncer transaction pooling
    and load-balanced PostgreSQL connections, since a cursor opened on
    one backend connection may not exist when the next fetch lands on a
    different one. Each chunk here is a fresh ``LIMIT``-bounded query
    that any pooled connection can serve.

    Memory stays bounded by ``chunk_size``. When ``max_records`` is
    set, iteration stops after yielding that many rows and emits a
    warning — use this as a safety net against accidentally walking
    a table that has grown unexpectedly large.
    """
    queryset = queryset.order_by("pk")
    last_pk = None
    yielded = 0
    while True:
        chunk_qs = queryset
        if last_pk is not None:
            chunk_qs = chunk_qs.filter(pk__gt=last_pk)
        chunk = list(chunk_qs[:chunk_size])
        if not chunk:
            return
        for obj in chunk:
            if max_records is not None and yielded >= max_records:
                logger.warning(
                    "chunked_queryset reached max_records=%d on %s; "
                    "iteration truncated",
                    max_records,
                    queryset.model.__name__,
                )
                return
            yield obj
            yielded += 1
        if len(chunk) < chunk_size:
            return
        last_pk = chunk[-1].pk


def validate_outbound_url(url: str) -> None:
    """
    Reject URLs that resolve to private, loopback, link-local, multicast,
    reserved, or otherwise non-public addresses. Use as a model field
    validator on user-supplied destination URLs (webhooks, callbacks,
    image-import sources) to defeat SSRF.

    Raises django.core.exceptions.ValidationError on rejection. The check
    is best-effort against DNS rebinding — call this again immediately
    before connecting (or use IP-pinned outbound HTTP) to defeat
    time-of-check / time-of-use bypasses.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https"):
        raise DjangoValidationError(
            f"URL scheme must be http or https, got {parsed.scheme!r}."
        )
    if not parsed.hostname:
        raise DjangoValidationError("URL must include a hostname.")

    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror as exc:
        raise DjangoValidationError(
            f"Hostname {parsed.hostname!r} could not be resolved: {exc}."
        )

    for *_, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except (ValueError, IndexError):
            continue
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise DjangoValidationError(
                f"URL host {parsed.hostname!r} resolves to a non-routable "
                f"address ({ip}); outbound webhook destinations must be public."
            )


CONSTANCE_PYTHON_TYPE_NAMES = {
    int: "integer",
    float: "float",
    bool: "boolean",
    str: "string",
    list: "list_field",
}


def get_constance_setting_type(key):
    """Type name of a Constance setting, as reported to clients.

    An explicit third element of the config tuple wins: a Python type is mapped
    to its name, a field name from CONSTANCE_ADDITIONAL_FIELDS is used as is.
    Otherwise the type is inferred from the default.
    """
    definition = settings.CONSTANCE_CONFIG[key]
    if len(definition) >= 3 and definition[2]:
        raw_type = definition[2]
        if isinstance(raw_type, type):
            return CONSTANCE_PYTHON_TYPE_NAMES.get(raw_type, raw_type.__name__)
        return raw_type
    return CONSTANCE_PYTHON_TYPE_NAMES.get(type(definition[0]), "string")


# Set on a request that Waldur builds and dispatches to one of its own views,
# for instance to carry out a marketplace order through the plugin's viewset.
# The view can then tell work Waldur has already authorized from a call made
# over HTTP. It is an attribute of the request object, which nothing a client
# sends can set.
_INTERNAL_REQUEST_ATTRIBUTE = "_waldur_internal_request"


def mark_internal_request(request):
    setattr(request, _INTERNAL_REQUEST_ATTRIBUTE, True)
    return request


def is_internal_request(request) -> bool:
    # DRF wraps the Django request; the mark is on the wrapped one.
    django_request = getattr(request, "_request", request)
    return getattr(django_request, _INTERNAL_REQUEST_ATTRIBUTE, False) is True
