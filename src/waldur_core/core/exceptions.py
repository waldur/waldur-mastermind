import pickle  # noqa: S403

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

    def __init__(self, wait, detail=None):
        super().__init__(wait=wait, detail=detail)
        self.detail = {"detail": self.detail, "retry_after": self.wait}


class IncorrectStateException(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = _("Cannot modify an object in its current state.")


class RuntimeStateException(Exception):
    pass


class ExtensionDisabled(APIException):
    status_code = status.HTTP_424_FAILED_DEPENDENCY
    default_detail = _("Extension is disabled.")


class IncorrectMethodException(APIException):
    status_code = status.HTTP_405_METHOD_NOT_ALLOWED
    default_detail = _("Method not allowed.")


class IncompleteProfileException(APIException):
    status_code = status.HTTP_428_PRECONDITION_REQUIRED
    default_detail = _(
        "User profile is incomplete. Please fill in all mandatory fields."
    )
    default_code = "incomplete_profile"

    def __init__(self, missing_fields=None, detail=None, code=None):
        super().__init__(detail=detail, code=code)
        if missing_fields:
            self.detail = {
                "detail": str(self.default_detail),
                "code": self.default_code,
                "missing_fields": missing_fields,
            }
