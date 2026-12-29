from ddt import data, ddt, unpack
from django.test import SimpleTestCase

from waldur_openportal import exceptions


@ddt
class ConvertToOpenPortalErrorTest(SimpleTestCase):
    @data(
        # Every leading letter of these is also in "RuntimeError{".
        ("RuntimeError{timeout reached}", "timeout reached"),
        ("RuntimeError{no such project}", "no such project"),
        ("Runtime trouble", "Runtime trouble"),
        # Only the wrapper's own brace is removed.
        ("RuntimeError{bad }{ input {x}}", "bad }{ input {x}"),
        ("unknown field {x}", "unknown field {x}"),
        ("OpenPortalError: no route", "no route"),
    )
    @unpack
    def test_message_is_kept_whole(self, raw, expected):
        error = exceptions.convert_to_openportal_error(raw)

        self.assertIs(type(error), exceptions.OpenPortalOtherError)
        self.assertEqual(error.message(), expected)

    @data(
        (
            "RuntimeError{ManagedProjectRejectedError: not offered}",
            exceptions.ManagedProjectRejectedError,
            "not offered",
        ),
        (
            "RuntimeError{ManagedProjectPendingError: awaiting approval}",
            exceptions.ManagedProjectPendingError,
            "awaiting approval",
        ),
        (
            "OpenPortalUnsupportedCommandError: no get_award here",
            exceptions.OpenPortalUnsupportedCommandError,
            "no get_award here",
        ),
    )
    @unpack
    def test_error_class_is_recognised(self, raw, error_class, expected):
        error = exceptions.convert_to_openportal_error(raw)

        self.assertIs(type(error), error_class)
        self.assertEqual(error.message(), expected)
