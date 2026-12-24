import copy
import json
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import date, datetime
from decimal import ROUND_UP, Decimal
from typing import Any, cast
from urllib.parse import urlencode

import structlog
from dateutil import parser
from django.contrib.auth.base_user import AbstractBaseUser
from django.utils.timezone import get_current_timezone
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate

from waldur_core.core import middleware as core_middleware
from waldur_core.core import models as core_models
from waldur_core.core.authentication import refresh_token
from waldur_core.core.utils import mark_internal_request
from waldur_core.logging import middleware as logging_middleware
from waldur_core.logging.middleware import get_event_context, set_event_context
from waldur_mastermind.common import mixins as common_mixins


def quantize_price(value: Decimal) -> Decimal:
    """
    Returns value rounded up to 2 places after the decimal point.
    :rtype: Decimal
    """
    return value.quantize(Decimal("0.01"), rounding=ROUND_UP)


def get_headers(user: core_models.User) -> dict[str, Any]:
    """
    It is assumed that localhost is specified in ALLOWED_HOSTS Django setting
    so that internal API requests are allowed.
    """
    token = refresh_token(user)
    return dict(
        content_type="application/json",
        HTTP_AUTHORIZATION="Token %s" % token.key,
        SERVER_NAME="localhost",
    )


def _call_view(view: Callable, request, **kwargs) -> Response:
    # Internal calls skip the middleware, so restore the caller's context, user and log vars.
    previous_context = copy.copy(get_event_context())
    previous_user = core_middleware.get_current_user()
    previous_log_vars = structlog.contextvars.get_contextvars()
    mark_internal_request(request)
    try:
        return view(request, **kwargs)
    finally:
        set_event_context(previous_context)
        core_middleware.set_current_user(previous_user)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(**previous_log_vars)


@contextmanager
def acting_as(user: core_models.User) -> Generator[Request]:
    """A request authenticated as ``user``, for work a task does on their behalf.

    Checks that read the caller's request get one for ``user``, and events
    logged meanwhile name them, as during an internal API call; the caller's
    context is restored afterwards. Unlike an internal API call, it refreshes
    no token of ``user``'s.
    """
    previous_context = copy.copy(get_event_context())
    previous_user = core_middleware.get_current_user()
    previous_log_vars = structlog.contextvars.get_contextvars()
    django_request = APIRequestFactory().post(
        "/", data="{}", content_type="application/json", SERVER_NAME="localhost"
    )
    force_authenticate(django_request, user=cast(AbstractBaseUser, user))
    mark_internal_request(django_request)
    logging_middleware.set_current_user(user)
    core_middleware.set_current_user(user)
    try:
        yield Request(django_request, parsers=[JSONParser()])
    finally:
        set_event_context(previous_context)
        core_middleware.set_current_user(previous_user)
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(**previous_log_vars)


def get_request(view: Callable, user: core_models.User, **extra) -> Response:
    factory = APIRequestFactory()
    request = factory.get("/", **get_headers(user))
    return _call_view(view, request, **extra)


def create_request(
    view: Callable,
    user: core_models.User,
    post_data: dict | None,
    query_params: dict | None = None,
    **kwargs,
) -> Response:
    factory = APIRequestFactory()
    path = "/" if not query_params else "/" + "?" + urlencode(query_params)
    request = factory.post(path, data=json.dumps(post_data), **get_headers(user))
    return _call_view(view, request, **kwargs)


def update_request(
    view: Callable,
    user: core_models.User,
    post_data: dict,
    **kwargs,
) -> Response:
    factory = APIRequestFactory()
    request = factory.patch("/", data=json.dumps(post_data), **get_headers(user))
    return _call_view(view, request, **kwargs)


def delete_request(
    view: Callable, user: core_models.User, query_params: dict | None = None, **extra
) -> Response:
    factory = APIRequestFactory()
    path = ""
    if query_params:
        path = "?" + urlencode(query_params)
    request = factory.delete(path, **get_headers(user))
    return _call_view(view, request, **extra)


def parse_datetime(timestr: str) -> datetime:
    return parser.parse(timestr).replace(tzinfo=get_current_timezone())


def parse_date(timestr: str) -> date:
    return parse_datetime(timestr).date()


def mb_to_gb(value: int | float | Decimal) -> Decimal:
    # In marketplace RAM and storage is stored in GB, but in plugin it is stored in MB.
    return quantize_price(Decimal(value) / 1024)


def prices_are_equal(
    x: Decimal | float | int | str, y: Decimal | float | int | str
) -> bool:
    exp = Decimal(".1") ** common_mixins.PRICE_DECIMAL_PLACES
    return Decimal(x).quantize(exp) == Decimal(y).quantize(exp)


def price_has_changed(previous, current) -> bool:
    """
    Tell a genuine price change from a mere change of representation.

    A price written back as a string or with a different number of trailing
    zeros -- which is what an offering sync does on every run -- differs from
    the stored value as a raw Python object while meaning exactly the same
    amount. Only a difference the values carry as numbers counts here.
    """
    if previous is None or current is None:
        return previous != current
    return not prices_are_equal(previous, current)
