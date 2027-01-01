import pickle  # noqa: S403
from typing import TYPE_CHECKING, Any, cast

from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.exceptions import APIException, Throttled


class ServiceBackendError(Exception):
    """Base exception for errors occurring during backend communication."""

    pass


class SerializableBackendError(ServiceBackendError):
    def __init__(self, *args, **kwargs):
        # Two failure modes the wrapping must survive:
        #
        # 1. Celery worker dying on deserialization. Some openstack client
        #    exceptions don't call Exception.__init__, so pickle round-trips
        #    them with invalid *args and the worker crashes. The pickle
        #    round-trip test below catches that.
        # 2. Celery JSON result backend losing the inner exception's message.
        #    ensure_serializable() falls back to safe_repr() when an arg
        #    can't be JSON-encoded, but only if the *outer* exception args
        #    aren't already exception instances — otherwise the inner
        #    exception is dropped or stringified inconsistently and the
        #    order's error_message ends up as bare "NotFound()". Eagerly
        #    stringifying any wrapped BaseException avoids both paths.
        args = list(args)
        for i, arg in enumerate(args):
            if isinstance(arg, BaseException):
                args[i] = str(arg).strip() or repr(arg) or type(arg).__name__
                continue
            try:
                # nosemgrep: semgrep.python-pickle-deserialization -- self-roundtrip check on local exception arg [#1696]
                pickle.loads(pickle.dumps(arg))  # noqa: S301
            except (pickle.PickleError, TypeError):
                args[i] = str(arg)

        super().__init__(*args, **kwargs)


class ServiceBackendRateLimited(SerializableBackendError):
    """Backend throttled the request; it is worth repeating after a pause.

    ``retry_after`` is the delay in seconds the backend asked for, or 0 when it
    did not say.
    """

    def __init__(self, message, retry_after=0):
        super().__init__(message, retry_after)
        self.retry_after = retry_after


class ServiceBackendNotImplemented(NotImplementedError):
    pass


class ThrottledWithRetryAfter(Throttled):
    """A 429 that says in its body, as well as in Retry-After, when to retry.

    The portal runs on another origin than the API, and a browser hides a
    response header from it unless the API exposes that header.
    """

    if TYPE_CHECKING:
        wait: int | None

    def __init__(self, wait, detail=None):
        super().__init__(wait=wait, detail=detail)
        # The stubs allow only text, but DRF renders the number as it is.
        self.detail = cast(
            dict[str, Any], {"detail": self.detail, "retry_after": self.wait}
        )


class IncorrectStateException(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = _("Cannot modify an object in its current state.")


class EditConflict(APIException):
    """Someone changed what the client is about to replace since it read it.

    ``conflicts`` lists each such field as it is now, so that the client can
    show both versions."""

    status_code = status.HTTP_409_CONFLICT
    default_detail = _("Changed by someone else since you opened it.")
    default_code = "edit_conflict"

    def __init__(self, conflicts):
        super().__init__()
        # Assigned, not passed: APIException would turn every value into text.
        self.detail = cast(
            dict[str, Any], {"detail": self.detail, "conflicts": conflicts}
        )


class RuntimeStateException(Exception):
    pass


class ExtensionDisabled(APIException):
    status_code = status.HTTP_424_FAILED_DEPENDENCY
    default_detail = _("Extension is disabled.")
