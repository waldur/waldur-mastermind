class OpenPortalError(Exception):
    pass

    def message(self):
        """
        Returns a user-friendly error message.
        """
        return "An unspecified OpenPortal error occurred."


class OpenPortalOtherError(OpenPortalError):
    def __init__(self, message=None):
        super().__init__()
        self._message = message

    def __str__(self):
        if self._message is None:
            return "OpenPortalError: An unspecified error occurred."
        else:
            return f"OpenPortalError: {self._message}"

    def __repr__(self):
        return f"OpenPortalError(message={self._message})"

    def message(self):
        if self._message is None:
            return "An unspecified error occurred."
        else:
            return self._message


class OpenPortalUnsupportedCommandError(OpenPortalError):
    """
    Raised when the remote portal does not understand a command we sent,
    which normally means it runs an older OpenPortal version. Callers use
    this to fall back to whatever local state they already hold.

    The openportal SDK now has one of its own. This one is still what the
    plugin raises: errors are rebuilt from the job's message, in
    convert_to_openportal_error(). See docs/guides/how-to-reconcile-a-fork.md,
    section 7.
    """

    def __init__(self, message=None):
        super().__init__()
        self._message = message

    def __str__(self):
        if self._message is None:
            return "OpenPortalUnsupportedCommandError: The remote portal does not support this command."
        else:
            return f"OpenPortalUnsupportedCommandError: {self._message}"

    def __repr__(self):
        return f"OpenPortalUnsupportedCommandError(message={self._message})"

    def message(self):
        if self._message is None:
            return "The remote portal does not support this command."
        else:
            return self._message


class ManagedProjectPermissionError(OpenPortalError):
    pass


class ManagedProjectRejectedError(ManagedProjectPermissionError):
    def __init__(self, message=None):
        super().__init__()
        self._message = message

    def __str__(self):
        if self._message is None:
            return "ManagedProjectRejectedError: The project is rejected."
        else:
            return f"ManagedProjectRejectedError: {self._message}"

    def __repr__(self):
        return f"ManagedProjectRejectedError(message={self._message})"

    def message(self):
        if self._message is None:
            return "The project is rejected."
        else:
            return self._message


class ManagedProjectPendingError(ManagedProjectPermissionError):
    def __init__(self, message=None):
        super().__init__()
        self._message = message

    def __str__(self):
        if self._message is None:
            return "ManagedProjectPendingError: The project is pending."
        else:
            return f"ManagedProjectPendingError: {self._message}"

    def __repr__(self):
        return f"ManagedProjectPendingError(message={self._message})"

    def message(self):
        if self._message is None:
            return "The project is pending."
        else:
            return self._message


RUNTIME_ERROR_PREFIX = "RuntimeError{"


def _unwrap_runtime_error(error_message: str) -> str:
    """
    Removes the ``RuntimeError{...}`` wrapper the portal agent adds, if present,
    as the openportal SDK does. Not ``lstrip``: that takes a set of characters
    and would eat the start of the message itself.
    """
    error_message = error_message.strip()
    if not error_message.startswith(RUNTIME_ERROR_PREFIX):
        return error_message
    return error_message.removeprefix(RUNTIME_ERROR_PREFIX).removesuffix("}").strip()


def convert_to_openportal_error(error_message: str) -> OpenPortalError:
    """
    Converts a Waldur OpenPortal error to an OpenPortalError.
    """
    error_message = _unwrap_runtime_error(error_message)

    if error_message.startswith("OpenPortalError: "):
        return OpenPortalOtherError(error_message.removeprefix("OpenPortalError: "))
    elif error_message.startswith("ManagedProjectRejectedError: "):
        return ManagedProjectRejectedError(
            error_message.removeprefix("ManagedProjectRejectedError: ")
        )
    elif error_message.startswith("ManagedProjectPendingError: "):
        return ManagedProjectPendingError(
            error_message.removeprefix("ManagedProjectPendingError: ")
        )
    elif error_message.startswith("OpenPortalUnsupportedCommandError: "):
        return OpenPortalUnsupportedCommandError(
            error_message.removeprefix("OpenPortalUnsupportedCommandError: ")
        )
    else:
        return OpenPortalOtherError(error_message)


class RemoteIdentifierConflictError(OpenPortalError):
    """
    The receiving portal reported a project identifier the awarding portal
    cannot adopt: another award over the same destination already holds it,
    or it names a portal that is not on the award's route.
    """

    def __init__(self, message):
        super().__init__(message)
        self._message = message

    def __str__(self):
        return self._message

    def message(self):
        return self._message


class LocalIdentifierInUseError(OpenPortalError):
    """
    The identifier an award would take from a project is still held by
    another award over the same destination.
    """

    def __init__(self, message):
        super().__init__(message)
        self._message = message

    def __str__(self):
        return self._message

    def message(self):
        return self._message
