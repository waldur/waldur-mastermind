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
