import enum
import json
import uuid
from decimal import Decimal
from typing import Any, cast

import meteorjson
from django.db.models.enums import ChoicesType
from django.utils.functional import Promise
from rest_framework import renderers
from rest_framework.settings import api_settings

from waldur_core import __version__
from waldur_core.core.fields import StringUUID

# JSON is encoded and decoded with meteorjson, Trail of Bits' patched fork of
# orjson: upstream orjson has unpatched vulnerabilities (CVE-2026-111182 and
# others), and the fork is maintained only until 2027-05-31 (#1652).


def _json_default(obj: Any) -> Any:
    """Convert the types meteorjson does not serialize natively."""
    if isinstance(obj, StringUUID):
        # meteorjson raises for uuid.UUID subclasses.
        return str(obj)
    if isinstance(obj, dict):
        return dict(obj)
    if isinstance(obj, list):
        return list(obj)
    if isinstance(obj, Decimal):
        return str(obj) if api_settings.COERCE_DECIMAL_TO_STRING else float(obj)
    # Promise=lazy i18n, ChoicesType=enum class, enum.Enum=enum members
    if isinstance(obj, str | uuid.UUID | Promise | ChoicesType | enum.Enum):
        return str(obj)
    if hasattr(obj, "tolist"):
        return obj.tolist()
    if hasattr(obj, "__iter__"):
        return list(obj)


class WaldurJSONRenderer(renderers.BaseRenderer):
    """JSON renderer backed by meteorjson, with support for StringUUID."""

    format = "json"
    media_type = "application/json"
    html_media_type = "text/html"
    charset = None
    options = meteorjson.OPT_SERIALIZE_NUMPY

    def render(
        self,
        data: Any,
        media_type: str | None = None,
        renderer_context: dict | None = None,
    ) -> bytes:
        if data is None:
            return b""

        # OPT_NON_STR_KEYS coerces non-string dict keys (int, uuid, enum, ...)
        # to strings, matching stdlib json.dumps. Without it the encoder raises
        # "Dict key must be str", turning e.g. a DRF ListField validation error
        # (keyed by integer item index) into a 500 instead of a clean 400.
        options = self.options | meteorjson.OPT_NON_STR_KEYS
        if media_type and self.html_media_type in media_type:
            options |= meteorjson.OPT_INDENT_2

        return meteorjson.dumps(data, default=_json_default, option=options)


class BrowsableAPIRenderer(renderers.BrowsableAPIRenderer):
    """
    HTML renderer used to self-document the API.

    This renderer populates version of the server running
    to the context.
    """

    def get_context(self, data, accepted_media_type, renderer_context):
        context = super().get_context(data, accepted_media_type, renderer_context)
        context["version"] = __version__
        return context


class PlainTextRenderer(renderers.BaseRenderer):
    media_type = "text/plain"
    format = "txt"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        if isinstance(data, dict):
            data = json.dumps(data)
        return data.encode(cast(str, self.charset))
