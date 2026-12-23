import html
import re
from typing import cast

import nh3

ALLOWED_TAGS = {
    "a",
    "b",
    "blockquote",
    "code",
    "em",
    "i",
    "li",
    "ol",
    "strong",
    "ul",
    "p",
    "span",
    "u",
    "s",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "sub",
    "sup",
    "pre",
    "br",
}


ALLOWED_ATTRIBUTES = {
    "a": {"href"},
    "p": {"style"},
    "span": {"style"},
}


def clean_html(value):
    return nh3.clean(
        value,
        tags=ALLOWED_TAGS,
        attributes=ALLOWED_ATTRIBUTES,
    )


#: The entities nh3 writes for characters of text, which it re-serialises as HTML.
_TEXT_ENTITY = re.compile(r"&(amp|lt|gt|nbsp);")

#: What may follow ``<`` for an HTML parser to read it as markup: a tag, an end
#: tag, a comment or declaration, a processing instruction.
_MARKUP_START = re.compile(r"[A-Za-z/!?]")

#: A character reference after ``&``. The longest named one has 31 characters
#: before its ``;``, so a longer run of letters cannot be one, and matching it
#: only to rule that out would cost time on a long value.
_REFERENCE_NAME = re.compile(r"#?[A-Za-z0-9]{0,31};?")


def _starts_reference(value, pos):
    """Whether ``&`` before ``value[pos:]`` would be read as a character reference."""
    # Every part of the pattern is optional, so it always matches.
    name = cast(re.Match[str], _REFERENCE_NAME.match(value, pos)).group()
    return bool(name) and html.unescape("&" + name) != "&" + name


def _unescape_text_entity(match):
    # What follows is matched in place: slicing it off would copy the rest of
    # the value for every entity, which is quadratic in a long one.
    entity, value, end = match.group(1), match.string, match.end()
    if entity == "gt":
        return ">"
    if entity == "nbsp":
        return "\u00a0"
    if entity == "lt":
        return match.group() if _MARKUP_START.match(value, end) else "<"
    return match.group() if _starts_reference(value, end) else "&"


def unescape_text(value):
    """Undo the escaping of text characters where the result reads the same.

    The value stays HTML that renders as it did, but text stays as it was
    typed: ``R&D`` rather than ``R&amp;D``. That matters because the fields
    cleaned this way are mostly Markdown, or shown as plain text, not HTML,
    and both show ``&amp;`` as it is stored.

    No markup can come back: ``&lt;`` stays escaped where ``<`` would start a
    tag, ``&amp;`` where ``&`` would start a character reference, and ``&quot;``,
    which nh3 writes only inside attribute values, is left alone. The entities
    that do become characters cannot start anything a later one could finish,
    so one pass over the value is enough, and running it again changes nothing.
    """
    return _TEXT_ENTITY.sub(_unescape_text_entity, value)


#: A Markdown backslash escape of ``<`` or ``&``, or an escaped backslash, which
#: is matched as a pair so that it cannot pair with the character after it.
_MARKDOWN_ESCAPE = re.compile(r"\\([\\<&])")

_MARKDOWN_ESCAPE_ENTITIES = {"\\": "\\\\", "<": "&lt;", "&": "&amp;"}


def escape_markdown_escapes(value):
    """Turn the Markdown editor's ``\\<`` and ``\\&`` into the entities they mean.

    The editor writes ``<b>`` typed as text as ``\\<b>``, ``a<b`` as ``a\\<b`` and
    ``a&copy;`` as ``a\\&copy;``. An HTML parser reads the ``<`` as the start of a
    tag and the ``&copy;`` as a character reference, so cleaning dropped the
    text or changed it. ``&lt;`` and ``&amp;`` are read as text, and Markdown
    renders them as the characters the escapes stood for.
    """
    return _MARKDOWN_ESCAPE.sub(
        lambda match: _MARKDOWN_ESCAPE_ENTITIES[match.group(1)], value
    )


#: A backslash pair, or a lone backslash right before markup or an entity.
_BACKSLASH_BEFORE_MARKUP = re.compile(r"\\\\|\\(?=[<&])")


def _escape_backslash_before_markup(value):
    """Make a lone backslash before markup a literal one: ``\\`` in Markdown.

    It can only be there if cleaning put the markup next to it, a closing tag
    for an element left open (``<b>x\\`` becomes ``<b>x\\</b>``). Left lone,
    it would read as the editor's escape of the ``<`` when the value is cleaned
    again, and the tag would become text.
    """
    return _BACKSLASH_BEFORE_MARKUP.sub(r"\\\\", value)


def clean_html_text(value):
    """Remove disallowed markup and keep the text as typed.

    See ``escape_markdown_escapes`` and ``unescape_text``. Cleaning the result
    again changes nothing.
    """
    cleaned = unescape_text(clean_html(escape_markdown_escapes(value)))
    return _escape_backslash_before_markup(cleaned)


def unescape_stored_text(apps, app_label, fields):
    """Apply ``unescape_text`` to values already stored, for a data migration.

    ``fields`` maps a model name to the names of its fields. Only values that
    contain an entity are read, and each changed row is written on its own,
    without saving the model, so no signal or timestamp fires.

    A value is changed only if it is what cleaning stores, that is, cleaning
    leaves it as it is. ``unescape_text`` keeps such a value's markup as it
    was; in raw HTML that was never cleaned, an unescaped ``&gt;`` could end
    a tag that was left open and so make it markup.
    """
    for model_name, field_names in fields.items():
        model = apps.get_model(app_label, model_name)
        manager = model._base_manager
        for field_name in field_names:
            rows = (
                manager.filter(**{f"{field_name}__contains": "&"})
                .values_list("pk", field_name)
                .iterator()
            )
            for pk, value in rows:
                if clean_html(value) != value:
                    continue
                unescaped = unescape_text(value)
                if unescaped != value:
                    manager.filter(pk=pk).update(**{field_name: unescaped})


#: The markup textile writes, which ``text2html`` keeps. Its output goes to
#: service desks and mail bodies as HTML, and textile passes raw HTML in its
#: input through, so anything else is dropped: a script, an image, an event
#: handler, a style that could restyle the agent's page.
RENDERED_TEXT_TAGS = ALLOWED_TAGS | {
    "abbr",
    "acronym",
    "caption",
    "cite",
    "dd",
    "del",
    "div",
    "dl",
    "dt",
    "ins",
    "table",
    "tbody",
    "td",
    "tfoot",
    "th",
    "thead",
    "tr",
}

RENDERED_TEXT_ATTRIBUTES = {"a": {"href", "title"}}


def clean_rendered_html(value):
    """HTML rendered from user text, confined to the markup textile writes."""
    return nh3.clean(
        value,
        tags=RENDERED_TEXT_TAGS,
        attributes=RENDERED_TEXT_ATTRIBUTES,
    )
