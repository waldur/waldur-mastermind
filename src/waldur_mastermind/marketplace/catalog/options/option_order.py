"""The display order of an offering's order inputs and resource options.

``Offering.options`` and ``Offering.resource_options`` each hold an ``options``
dict and an ``order`` list. Forms show only the options named in ``order``, in
that order: the dict itself has no order, as jsonb does not keep one. An
option missing from ``order`` would be saved yet never shown, and a key that
names no option, or appears twice, means nothing.
"""

from waldur_mastermind.common.serializers import split_visible_if_field

OPTION_FIELDS = ("options", "resource_options")


def _rule_parent(name, fields):
    """The option the visibility rule of option ``name`` depends on, if any."""
    option = fields.get(name)
    rule = option.get("visible_if") if isinstance(option, dict) else None
    field = rule.get("field") if isinstance(rule, dict) else None
    if not isinstance(field, str):
        return None
    parent, _ = split_visible_if_field(field, fields)
    return parent


def normalize_options_order(options):
    """``options`` with an ``order`` that names options once each.

    The first place of a repeated key is kept and keys naming no option are
    dropped. Options missing from ``order`` follow, sorted by key, each after
    the option its visibility rule depends on, so the order passes the rule
    check. A value that is not an options object, or needs no change, is
    returned as it is.
    """
    if not isinstance(options, dict):
        return options
    fields = options.get("options")
    if not isinstance(fields, dict):
        return options
    order = options.get("order")
    if not isinstance(order, list):
        order = []

    normalized = []
    placed = set()
    for key in order:
        if isinstance(key, str) and key in fields and key not in placed:
            normalized.append(key)
            placed.add(key)

    def place(key, visiting):
        if key in placed or key in visiting:
            return
        visiting.add(key)
        parent = _rule_parent(key, fields)
        if parent is not None:
            place(parent, visiting)
        normalized.append(key)
        placed.add(key)

    for key in sorted(key for key in fields if key not in placed):
        place(key, set())

    if normalized == options.get("order"):
        return options
    return {**options, "order": normalized}
