from django import template

from waldur_mastermind.marketplace_support.utils import format_ticket_link

register = template.Library()


@register.simple_tag
def desk_link(url, *parts):
    """A link to ``url`` titled by ``parts`` joined, in the desk's syntax."""
    return format_ticket_link("".join(str(part) for part in parts), url)
