"""Validation, visibility, and transformation of submitted option values."""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.secrets import is_secret_option, strip_secret_options
from waldur_mastermind.common.serializers import (
    VISIBLE_IF_OPERATOR_IN,
    VISIBLE_IF_OPERATOR_NOT_EMPTY,
    split_visible_if_field,
    strip_option_affixes,
    transform_option_value,
)
from waldur_mastermind.marketplace.option_registry import registry


def _nested_value(value, keys):
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _nested_value_matches(value, values):
    """Whether a key inside a structured option satisfies a visible_if rule.

    Its values say what the key holds: booleans for a flag, whose absence
    means false, as for a checkbox; strings for a choice or a list of them.
    """
    if values and all(isinstance(item, bool) for item in values):
        if value is None:
            value = False
        # Read as a boolean option's value is, so "true" or 1 sent by an API
        # client counts as ticked.
        try:
            value = serializers.BooleanField().to_internal_value(value)
        except serializers.ValidationError:
            return False
        return any(item is value for item in values)
    if isinstance(value, str):
        return value in values
    if isinstance(value, list):
        return any(isinstance(item, str) and item in values for item in value)
    return False


def get_submitted_secrets(options, attributes, hidden=None):
    """The values sent for secret options, by option name.

    Call it once validate_options has accepted the same values: it does not
    check them again. Hidden options and empty values give none.
    """
    if not isinstance(attributes, dict) or not options:
        return {}
    if hidden is None:
        hidden = get_hidden_options(options, attributes)
    return {
        name: attributes[name]
        for name, option in options.items()
        if name not in hidden
        and is_secret_option(option)
        and isinstance(attributes.get(name), str)
        and attributes[name] != ""
    }


def get_option_transforms(options, values, hidden=()):
    """The transforms that apply to the submitted values, by option name.

    Only string and text options with a transform and a typed value qualify.
    """
    if not isinstance(values, dict):
        return {}
    return {
        name: option["transform"]
        for name, option in options.items()
        if name not in hidden
        and registry.of(option).accepts_transform
        and option.get("transform")
        and isinstance(values.get(name), str)
        and values[name] != ""
    }


def transform_option_values(options, values, hidden=()):
    """The values with each option's transform applied, without validating them.

    For values that were stored before they were transformed: as the transform
    gives the same result twice, already transformed values are kept.
    """
    transforms = get_option_transforms(options, values, hidden)
    if not transforms:
        return values
    return {
        **values,
        **{
            name: transform_option_value(transform, values[name])
            for name, transform in transforms.items()
        },
    }


def _option_value_matches(option, value, values):
    """Whether a submitted option value satisfies a visible_if rule."""
    field_type = option.get("type")
    if field_type == "boolean":
        # An unticked checkbox is not submitted at all, so a missing value
        # means false; otherwise a "show when unchecked" rule never matches.
        if value is None:
            value = False
        try:
            value = serializers.BooleanField().to_internal_value(value)
        except serializers.ValidationError:
            return False
        return any(isinstance(item, bool) and item is value for item in values)
    if value is None:
        return False
    if field_type == "select_string":
        return isinstance(value, str) and value in values
    if field_type == "select_string_multi":
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, list | tuple | set):
            return False
        return any(isinstance(item, str) and item in values for item in value)
    return False


def _is_empty_option_value(value):
    """A blank text, an empty list or object, or nothing; False and 0 are values."""
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, list | tuple | dict):
        return not value
    return value is None


def _visible_if_matches(option, value, rule):
    """Whether a submitted option value satisfies a visible_if rule."""
    operator = rule.get("operator") or VISIBLE_IF_OPERATOR_IN
    if operator == VISIBLE_IF_OPERATOR_NOT_EMPTY:
        return not _is_empty_option_value(value)
    if operator == VISIBLE_IF_OPERATOR_IN:
        return _option_value_matches(option, value, rule.get("values") or [])
    return False


def get_hidden_options(options, values):
    """Names of the options hidden by their visible_if rules.

    An option with a visible_if rule is shown only when the option it refers
    to is itself shown and its value matches one of the rule's values, or,
    for a rule with the not_empty operator, has any value at all. A hidden
    option counts as having no value, so hiding cascades down a chain. A rule
    that refers to an unknown option, or that is part of a cycle, hides the
    option; both are rejected when the offering is saved.

    Rules look only at the submitted values: a parent's `default` does not
    count, and the frontend does not apply option defaults either.
    """
    if not isinstance(values, dict):
        values = {}
    visibility = {}

    def as_dict(option):
        return option if isinstance(option, dict) else {}

    def is_visible(name, path):
        if name in visibility:
            return visibility[name]
        rule = as_dict(options[name]).get("visible_if")
        if not rule:
            result = True
        else:
            parent, keys = split_visible_if_field(rule.get("field"), options)
            rule_values = rule.get("values") or []
            if parent is None or parent in path:
                result = False
            elif (
                keys
                and (rule.get("operator") or VISIBLE_IF_OPERATOR_IN)
                != VISIBLE_IF_OPERATOR_IN
            ):
                # Only a rule on given values may name a key inside an option.
                result = False
            elif keys:
                parent_option = as_dict(options[parent])
                result = (
                    bool(registry.of(parent_option).visible_if_keys)
                    and is_visible(parent, path | {name})
                    and _nested_value_matches(
                        _nested_value(values.get(parent), keys), rule_values
                    )
                )
            else:
                result = is_visible(parent, path | {name}) and _visible_if_matches(
                    as_dict(options[parent]), values.get(parent), rule
                )
        visibility[name] = result
        return result

    return {name for name in options if not is_visible(name, frozenset({name}))}


def validate_options(
    options,
    attributes,
    optional=False,
    hidden=None,
    stored=None,
    trust_provider_end=False,
):
    """Validate submitted option values and return the values to store.

    Hidden options are dropped, and the values of options with a `transform`
    are rewritten (see transform_option_value). Their pattern is checked
    against the part the user typed, before the transform.

    `hidden` is the set of hidden option names. When omitted it is worked out
    from `attributes`; callers that validate a partial update pass the set
    computed from the merged values instead.

    `stored` holds the values already stored for the order or resource being
    changed: an ipsec_vpn_config option keeps its provider end from them, and
    no_overlap_with checks against them the options not submitted. With
    `trust_provider_end`, the provider's own update, a submitted provider end
    replaces the stored one.
    """
    if hidden is None:
        hidden = get_hidden_options(options, attributes)
    transforms = get_option_transforms(options, attributes, hidden)
    data = attributes
    if transforms:
        data = {
            **attributes,
            **{
                name: strip_option_affixes(transform, attributes[name])
                for name, transform in transforms.items()
            },
        }
        # Only the prefix or suffix leaves nothing typed; say so rather than
        # report the field as blank, as the user did type something.
        affix_only = {
            name: _("Enter a value besides the prefix and suffix.")
            for name in transforms
            if data[name] == ""
        }
        if affix_only:
            raise serializers.ValidationError(affix_only)
    fields = {}

    stored = stored if isinstance(stored, dict) else {}
    for name, option in options.items():
        if name in hidden:
            continue
        field = registry.of(option).build_field(
            name,
            option,
            optional=optional,
            stored=stored,
            trust_provider_end=trust_provider_end,
        )
        if field is not None:
            fields[name] = field

    validators = []
    for name, option in options.items():
        if name in hidden:
            continue
        if "validators" in option:
            for validator in option["validators"]:
                if validator.get("target_field") in hidden:
                    continue
                validator["source_field"] = name
                validators.append(validator)

    if validators:

        def validate(self, attrs):
            for validator in validators:
                source = attrs.get(validator["source_field"])
                target = attrs.get(validator["target_field"])
                if source is None or target is None:
                    continue

                error_msg = None
                if validator["type"] == "gt" and source <= target:
                    error_msg = f"{validator['source_field']} must be greater than {validator['target_field']}"
                elif validator["type"] == "gte" and source < target:
                    error_msg = f"{validator['source_field']} must be greater than or equal to {validator['target_field']}"
                elif validator["type"] == "lt" and source >= target:
                    error_msg = f"{validator['source_field']} must be less than {validator['target_field']}"
                elif validator["type"] == "lte" and source > target:
                    error_msg = f"{validator['source_field']} must be less than or equal to {validator['target_field']}"

                if error_msg:
                    raise serializers.ValidationError(
                        {validator["source_field"]: error_msg}
                    )
            return attrs

        fields["validate"] = validate

    serializer_class = type("AttributesSerializer", (serializers.Serializer,), fields)
    serializer = serializer_class(data=data)
    serializer.is_valid(raise_exception=True)
    visible_options = {name: options[name] for name in serializer.fields}
    registry.run_cross_value_checks(visible_options, serializer.validated_data, stored)
    # What the field cannot see, such as the database, its type checks.
    registry.run_value_checks(options, serializer.validated_data)

    values = strip_hidden_options(
        options, strip_non_input_options(options, attributes), hidden
    )
    # Values whose field cleans them are stored cleaned, so that consumers
    # such as a provider's automation get the checked shape.
    for name, field in serializer.fields.items():
        if registry.of(options[name]).stores_cleaned and name in values:
            values[name] = serializer.validated_data.get(name, values[name])
    # A secret is never stored with the values; the caller takes it from the
    # submitted ones (get_submitted_secrets) and stores it encrypted.
    values = strip_secret_options(
        values, [name for name, option in options.items() if is_secret_option(option)]
    )
    return transform_option_values(options, values, hidden)


def strip_non_input_options(options, values):
    """Drop values sent for options the customer never fills in."""
    if not isinstance(values, dict):
        return values
    return {
        key: value
        for key, value in values.items()
        if registry.of(options.get(key)).takes_input
    }


def strip_hidden_options(options, values, hidden=None):
    """Drop the values of hidden options from a dict of option values."""
    if not isinstance(values, dict):
        return values
    if hidden is None:
        hidden = get_hidden_options(options, values)
    if not hidden:
        return values
    return {key: value for key, value in values.items() if key not in hidden}
