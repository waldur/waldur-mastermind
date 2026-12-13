import io

from django.test import SimpleTestCase
from rest_framework.exceptions import ParseError

from waldur_core.core.parsers import WaldurJSONParser


class WaldurJSONParserTest(SimpleTestCase):
    def parse(self, body: bytes):
        return WaldurJSONParser().parse(io.BytesIO(body))

    def test_object_is_parsed(self):
        self.assertEqual(
            self.parse('{"name": "Ünïcode", "items": [1, 2.5, null, true]}'.encode()),
            {"name": "Ünïcode", "items": [1, 2.5, None, True]},
        )

    def test_distinct_keys_keep_their_values(self):
        body = b'{"is_staff": false, "is_support": true, "name": "x"}'
        self.assertEqual(
            self.parse(body), {"is_staff": False, "is_support": True, "name": "x"}
        )

    def test_malformed_json_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            self.parse(b'{"name": ')

    def test_invalid_encoding_is_a_parse_error(self):
        with self.assertRaises(ParseError):
            self.parse(b'{"name": "\xff"}')
