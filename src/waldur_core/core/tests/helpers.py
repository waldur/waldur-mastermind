import contextlib
import copy
import importlib.resources
import io
import json
from collections.abc import Iterable
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

import psycopg
import pypdf
from django.apps import apps
from django.conf import settings
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import Model
from django.http import HttpResponseBase, HttpResponseRedirect, StreamingHttpResponse
from django.test.utils import override_settings
from django.utils import timezone
from rest_framework.exceptions import APIException
from rest_framework.test import APITestCase
from reversion.models import Version, VersionQuerySet

from waldur_core.core.enums import ReauthenticationMethod
from waldur_core.core.models import (
    DESCRIPTION_LENGTH,
    Notification,
    PersonalAccessToken,
    ReauthenticationGrant,
)

# 3600 characters of links: shorter than DESCRIPTION_LENGTH as typed, but HTML
# sanitisation adds rel="noopener noreferrer" to each link and pushes it over
# the limit. Any HTMLCleanField over a bounded column must reject it with 400
# rather than let it reach the database and raise DataError.
EXPANDING_DESCRIPTION = '<a href="x">y</a> ' * 200

assert len(EXPANDING_DESCRIPTION) < DESCRIPTION_LENGTH


if TYPE_CHECKING:
    # What a test mixin is mixed into. A mixin that names it as its base may use
    # the client and the assertions; at run time it adds nothing.
    ApiTestCaseHost = APITestCase
else:
    ApiTestCaseHost = object


def present[T](value: T | None) -> T:
    """The value, which the test relies on being there."""
    assert value is not None
    return value


def streamed_content(response: HttpResponseBase) -> bytes:
    """The whole body of a streaming response."""
    streaming = cast(StreamingHttpResponse, response)
    return b"".join(cast("Iterable[bytes]", streaming.streaming_content))


def redirect_url(response: HttpResponseBase) -> str:
    """Where a redirect response points to."""
    return cast(HttpResponseRedirect, response).url


def html_body(message: EmailMessage) -> str:
    """The first alternative of a sent message, which is its HTML version."""
    return str(cast(EmailMultiAlternatives, message).alternatives[0][0])


def error_detail(error: APIException) -> Any:
    """The detail of an API error, whose shape the test knows and the stubs do not."""
    return error.detail


def versions_of(instance: Model) -> VersionQuerySet:
    """The recorded versions of an object, latest first."""
    # Through all(): ty does not see the queryset's methods on the manager itself.
    return Version.objects.all().get_for_object(instance)


# Valid JSON, but not the object an endpoint expects.
NON_OBJECT_BODIES = ([], ["x"], [{}], "x", "", 1, True, None)


class NonObjectBodyMixin(ApiTestCaseHost):
    """For the tests of an endpoint that reads the body before a serializer does."""

    def send_json(self, url, body, method="post"):
        # Encoded here: the test client sends no body at all for None.
        return getattr(self.client, method)(
            url, json.dumps(body), content_type="application/json"
        )

    def assert_non_object_body_refused(self, url, method="post"):
        for body in NON_OBJECT_BODIES:
            with self.subTest(url=url, method=method, body=body):
                response = self.send_json(url, body, method)

                self.assertEqual(response.status_code, 400, response.data)
                self.assertEqual(response.data, ["Expected an object."])


def override_waldur_core_settings(**kwargs):
    waldur_settings = copy.deepcopy(settings.WALDUR_CORE)
    waldur_settings.update(kwargs)
    return override_settings(WALDUR_CORE=waldur_settings)


def load_json_resource(path, root):
    if root.startswith("src"):
        parts = root.split(".")
        root = ".".join(parts[1:-1])
    with importlib.resources.files(root).joinpath(path).open() as fp:
        return json.load(fp)


def reauthenticated(user, action, method=ReauthenticationMethod.PASSWORD):
    """Test client keyword arguments that carry a fresh grant for one action.

    For tests of something else that pass through a change requiring
    re-authentication; how a grant is obtained is tested on its own.
    """
    _grant, secret = ReauthenticationGrant.issue(
        user, action, method, timedelta(minutes=5)
    )
    return {"HTTP_X_REAUTHENTICATION_GRANT": secret}


def create_pat(user, name="test token", scopes=None, **kwargs):
    """Create a PAT and return it with its plaintext token.

    There is no factory: only the sha256 hash is stored, so the plaintext exists
    solely as the return value of PersonalAccessToken.generate_token.
    """
    expires_at = kwargs.pop("expires_at", timezone.now() + timedelta(days=30))
    full_token, prefix, token_hash = PersonalAccessToken.generate_token(expires_at)
    pat = PersonalAccessToken.objects.create(
        user=user,
        name=name,
        token_prefix=prefix,
        token_hash=token_hash,
        scopes=scopes or [],
        expires_at=expires_at,
        **kwargs,
    )
    return pat, full_token


def dropped_connection(noticed=True):
    """Open a connection to the default database, and have the server drop it.

    This is what a process holds once the server has ended its connection -- a
    restart, a failover, an idle timeout. By default the process has tried to
    use it since: psycopg reports it closed, and ``fileno()`` raises
    ``OperationalError``. With ``noticed=False`` it has not, so psycopg still
    reports it open and the code under test is the first to find it dropped.
    """
    wrapper = connections[DEFAULT_DB_ALIAS]
    params = wrapper.get_connection_params()
    lost = wrapper.get_new_connection(params)
    killer = wrapper.get_new_connection(params)
    try:
        (terminated,) = killer.execute(
            "SELECT pg_terminate_backend(%s, 5000)", (lost.info.backend_pid,)
        ).fetchone()
    finally:
        killer.close()
    assert terminated, "the server did not drop the connection"
    if noticed:
        with contextlib.suppress(psycopg.OperationalError):
            lost.execute("SELECT 1")
        assert lost.closed, "psycopg did not notice the dropped connection"
    return lost


@contextlib.contextmanager
def lost_default_connection(noticed=True):
    """Put a connection the server has dropped in place of the default one.

    See ``dropped_connection`` for ``noticed``. The default connection is
    restored on exit, and one that the code under test opened in its place is
    closed.
    """
    wrapper = connections[DEFAULT_DB_ALIAS]
    lost = dropped_connection(noticed)
    saved = wrapper.connection
    wrapper.connection = lost
    try:
        yield lost
    finally:
        if wrapper.connection not in (None, lost):
            wrapper.connection.close()
        wrapper.connection = saved
        lost.close()


def assert_uses_bundled_font(testcase, content: bytes):
    """Every font in the PDF is the bundled Source Sans 3.

    Typst neither fails nor warns when a font directory is missing or a family
    is unknown: it prints in a fallback font, so only the PDF tells.
    """
    reader = pypdf.PdfReader(io.BytesIO(content))
    fonts = {
        str(font["/BaseFont"])
        for page in reader.pages
        for font in cast(Any, page["/Resources"])["/Font"].values()
    }
    testcase.assertTrue(fonts)
    for font in fonts:
        testcase.assertIn("SourceSans3", font)


def enable_notifications(*keys):
    """Register and switch on each notification ``app.event``, so that
    ``broadcast_mail`` sends and records it."""
    for key in keys:
        Notification.objects.update_or_create(key=key, defaults={"enabled": True})


def recorded_recipients(key) -> set:
    """``{(user, email)}`` of the per-recipient records of notification
    ``key``: ``user`` is None where the recipient was a bare address."""
    deliveries = apps.get_model("logging", "NotificationDelivery").objects
    return {
        (row.user, row.email)
        for row in deliveries.filter(notification_key=key).select_related("user")
    }


def recorded_scopes(key) -> set:
    """The scopes of the per-recipient records of notification ``key``."""
    deliveries = apps.get_model("logging", "NotificationDelivery").objects
    return {row.scope for row in deliveries.filter(notification_key=key)}


def mailed_addresses(outbox) -> list:
    """Every address a message in ``outbox`` went to, sorted, repeats kept."""
    return sorted(
        address
        for message in outbox
        for address in [*message.to, *message.cc, *message.bcc]
    )
