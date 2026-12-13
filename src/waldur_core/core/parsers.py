from typing import Any

import meteorjson
from django.conf import settings
from rest_framework.exceptions import ParseError
from rest_framework.parsers import BaseParser


class WaldurJSONParser(BaseParser):
    """Parses a JSON request body with meteorjson.

    meteorjson is Trail of Bits' patched fork of orjson. Upstream orjson
    caches object keys by a 64-bit hash without comparing the strings, so a
    crafted key could take another key's place in this or a later request
    (CVE-2026-111182); the fork keeps colliding keys apart (#1652).
    """

    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None) -> Any:
        parser_context = parser_context or {}
        encoding = parser_context.get("encoding", settings.DEFAULT_CHARSET)
        try:
            return meteorjson.loads(stream.read().decode(encoding))
        except (meteorjson.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ParseError(f"JSON parse error - {exc}")
