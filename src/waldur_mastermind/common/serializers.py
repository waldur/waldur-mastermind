import logging
import uuid

import regex
from django.core.validators import MinValueValidator
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common import option_types
from waldur_mastermind.common.secrets import is_secret_option, strip_secret_options

logger = logging.getLogger(__name__)


class StringListSerializer(serializers.ListField):
    child = serializers.CharField()


class EmailListSerializer(serializers.ListField):
    child = serializers.EmailField()


class ConditionalCascadeField(serializers.DictField):
    """Field for conditional cascade selections that stores step-value mappings"""


class StorageFolderManagerField(serializers.Serializer):
    storage_data_type = serializers.CharField(required=True)
    permissions = serializers.CharField(required=True)
    hard_quota_space = serializers.FloatField(
        required=False, validators=[MinValueValidator(0.01)]
    )
    soft_quota_inodes = serializers.IntegerField(
        required=False, validators=[MinValueValidator(1)]
    )
    hard_quota_inodes = serializers.IntegerField(
        required=False, validators=[MinValueValidator(1)]
    )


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


RESOURCE_REFERENCE_FIELD_TYPE = "resource_reference"
RESOURCE_REFERENCE_SCOPE_PROJECT = "project"
RESOURCE_REFERENCE_SCOPE_ORGANIZATION = "organization"
RESOURCE_REFERENCE_SCOPES = (
    (RESOURCE_REFERENCE_SCOPE_PROJECT, "Project"),
    (RESOURCE_REFERENCE_SCOPE_ORGANIZATION, "Organization"),
)
# Resource states a reference may accept, as the API names them. Terminated
# resources are gone and cannot be referred to.
RESOURCE_REFERENCE_STATES = ("Creating", "OK", "Erred", "Updating", "Terminating")
RESOURCE_REFERENCE_DEFAULT_STATES = ("OK",)
# Per reference input, so that one order cannot list a whole organization.
RESOURCE_REFERENCE_MAX_COUNT = 100


def _positive_int(value, default):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def read_resource_reference_config(option):
    """A resource_reference option's settings, read defensively, as options
    imported with an offering are stored as given: offering UUIDs as hex,
    the scope, the allowed state labels (OK by default), and the counts
    (at most one by default)."""
    config = (option or {}).get("resource_reference_config")
    if not isinstance(config, dict):
        config = {}
    offering_uuids = []
    raw_uuids = config.get("offering_uuids")
    for value in raw_uuids if isinstance(raw_uuids, list) else []:
        try:
            offering_uuids.append(uuid.UUID(str(value)).hex)
        except (TypeError, ValueError, AttributeError):
            continue
    states = config.get("allowed_states")
    states = [
        label
        for label in (states if isinstance(states, list) else [])
        if label in RESOURCE_REFERENCE_STATES
    ] or list(RESOURCE_REFERENCE_DEFAULT_STATES)
    return {
        "offering_uuids": offering_uuids,
        "scope": config.get("scope"),
        "allowed_states": states,
        "min_count": _positive_int(config.get("min_count"), None),
        "max_count": min(
            _positive_int(config.get("max_count"), 1), RESOURCE_REFERENCE_MAX_COUNT
        ),
    }


class ResourceReferenceField(serializers.Field):
    """References to existing resources: a list of resource UUIDs, or of
    objects with a ``uuid``, as a stored value holds them.

    Only the shape and the count are checked here; which resources the
    option accepts is checked against the database where the order's
    project is known (marketplace.resources.option_references). The value is
    stored as ``[{"uuid": ...}]`` until then.
    """

    default_error_messages = {
        "not_a_list": _("Expected a list of resources."),
        "invalid": _("Each resource must be given by its UUID."),
        "duplicate": _("Resource {uuid} is listed more than once."),
        "too_few": _("Select at least {count} resources."),
        "empty": _("Select at least one resource."),
        "too_many": _("Select at most {count} resources."),
        "only_one": _("Select only one resource."),
    }

    def __init__(self, *args, **kwargs):
        self.config = read_resource_reference_config(
            {"resource_reference_config": kwargs.pop("config", None)}
        )
        super().__init__(*args, **kwargs)

    def to_internal_value(self, data):
        if isinstance(data, (str, dict)):
            data = [data]
        if not isinstance(data, list):
            self.fail("not_a_list")
        uuids = []
        for item in data:
            raw = item.get("uuid") if isinstance(item, dict) else item
            try:
                normalized = uuid.UUID(raw).hex
            except (TypeError, ValueError, AttributeError):
                self.fail("invalid")
            if normalized in uuids:
                self.fail("duplicate", uuid=normalized)
            uuids.append(normalized)
        minimum = self.config.get("min_count")
        maximum = self.config["max_count"]
        if not uuids and self.required:
            self.fail("empty")
        if uuids and minimum and len(uuids) < minimum:
            self.fail("too_few", count=minimum)
        if len(uuids) > maximum:
            self.fail("only_one" if maximum == 1 else "too_many", count=maximum)
        return [{"uuid": value} for value in uuids]

    def to_representation(self, value):
        return value


# The order form's pick of an offering release (see builtin_option_types).
RELEASE_FIELD_TYPE = "release"

# What each option type accepts, takes and stores is declared on its
# OptionType (waldur_mastermind.common.option_types).

# How a visible_if rule reads the option it refers to: "in" shows the option
# when that one has one of the rule's values, "not_empty" when it has any.
VISIBLE_IF_OPERATOR_IN = "in"
VISIBLE_IF_OPERATOR_NOT_EMPTY = "not_empty"
VISIBLE_IF_OPERATORS = (VISIBLE_IF_OPERATOR_IN, VISIBLE_IF_OPERATOR_NOT_EMPTY)


def split_visible_if_field(field, options):
    """The option a visible_if rule refers to, and the path of keys into it.

    A field naming an option refers to that option, as it always has; one
    that does not is read as "<option>.<key>[.<key>...]". Returns (name, ())
    for a plain field and (None, ()) for a path that names no option.
    """
    if not isinstance(field, str):
        return None, ()
    if field in options:
        return field, ()
    name, _, path = field.partition(".")
    keys = tuple(path.split(".")) if path else ()
    if name not in options or not keys or not all(keys):
        return None, ()
    return name, keys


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


# Option types whose value can be checked against a provider-defined pattern.
MAX_PATTERN_LENGTH = 500
# Patterns come from providers and run on every order, so a pathological one
# (catastrophic backtracking) must give up instead of hanging a worker.
PATTERN_MATCH_TIMEOUT = 0.1


def compile_option_pattern(pattern):
    """Compile a provider-defined option pattern.

    ASCII mode gives \\w, \\d, \\s and \\b the meaning they have in JavaScript,
    so the check Homeport repeats in the order form accepts the same values.
    Raises regex.error for an invalid pattern.
    """
    return regex.compile(pattern, flags=regex.ASCII)


def option_pattern_matches(pattern, value):
    """Whether the whole value matches the pattern.

    Raises regex.error for an invalid pattern and TimeoutError when matching
    takes longer than PATTERN_MATCH_TIMEOUT seconds.
    """
    compiled = compile_option_pattern(pattern)
    return compiled.fullmatch(value, timeout=PATTERN_MATCH_TIMEOUT) is not None


class OptionPatternValidator:
    def __init__(self, name, pattern, message=None):
        self.name = name
        self.pattern = pattern
        self.message = message or _("Value must match the pattern %(pattern)s.") % {
            "pattern": pattern
        }

    def __call__(self, value):
        try:
            matches = option_pattern_matches(self.pattern, value)
        except regex.error:
            # Patterns are compiled when the offering is saved, so this is
            # only reachable through data written around the serializer.
            raise serializers.ValidationError(
                _(
                    "The validation pattern of this option is invalid. "
                    "Please contact the service provider."
                )
            )
        except TimeoutError:
            # The customer cannot fix this, so make it visible to operators.
            logger.warning(
                "Pattern of offering option %s timed out after %ss on a "
                "%s-character value: %r",
                self.name,
                PATTERN_MATCH_TIMEOUT,
                len(value),
                self.pattern,
            )
            raise serializers.ValidationError(
                _(
                    "Value could not be checked against the pattern in time. "
                    "Please contact the service provider."
                )
            )
        if not matches:
            raise serializers.ValidationError(self.message)


# Option types whose value can be rewritten before it is stored.
TRANSFORM_CASES = ("lower", "upper")

# Groups an offering's order inputs fall into, in the order the order form
# shows them, one step each. An input without a group, or with one Waldur
# does not know (options imported unvalidated), is in the main group.
OPTION_GROUP_MAIN = "main"
OPTION_GROUPS = (
    (OPTION_GROUP_MAIN, "Main"),
    ("compute", "Cluster / Compute"),
    ("networking", "Networking"),
    ("access", "Access configuration"),
    ("storage", "Storage & backups"),
    ("addons", "Add-ons"),
    ("credentials", "Credentials"),
    ("security", "Security & compliance"),
    ("support", "Contacts & support"),
    ("billing", "Billing & contract"),
    ("advanced", "Advanced"),
)
OPTION_GROUP_KEYS = tuple(key for key, _ in OPTION_GROUPS)


def get_option_group(option):
    """The group an order input is shown in; main when it names none."""
    group = option.get("group") if isinstance(option, dict) else None
    return group if group in OPTION_GROUP_KEYS else OPTION_GROUP_MAIN


def order_by_option_group(options, keys):
    """``keys`` sorted by their inputs' groups, keeping their order within a
    group, as the order form shows them."""
    options = options or {}
    return sorted(
        keys,
        key=lambda key: OPTION_GROUP_KEYS.index(get_option_group(options.get(key))),
    )


MAX_TRANSFORM_AFFIX_LENGTH = 100


def strip_option_affixes(transform, value):
    """The part of a value the user typed, without the transform's prefix and suffix.

    A stored value comes back already transformed when a pending order or a
    resource's options are edited, so the prefix and suffix are removed if the
    value carries them. That keeps transform_option_value from adding them twice.
    With a case set, the user may type the prefix in either case ("ACME-logs"),
    so the affixes are matched ignoring case.
    """
    prefix = transform.get("prefix") or ""
    suffix = transform.get("suffix") or ""

    def fold(text):
        return text.lower() if transform.get("case") else text

    if prefix and fold(value[: len(prefix)]) == fold(prefix):
        value = value[len(prefix) :]
    if (
        suffix
        and len(value) >= len(suffix)
        and fold(value[-len(suffix) :]) == fold(suffix)
    ):
        value = value[: -len(suffix)]
    return value


def transform_option_value(transform, value):
    """The value to store for a submitted one, by the option's transform.

    Applying it to its own result gives the same value. The case applies only
    to the part the user typed: the prefix and suffix are kept as written.
    """
    value = strip_option_affixes(transform, value)
    case = transform.get("case")
    if case == "lower":
        value = value.lower()
    elif case == "upper":
        value = value.upper()
    return "{}{}{}".format(
        transform.get("prefix") or "", value, transform.get("suffix") or ""
    )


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
        and option_types.of(option).accepts_transform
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
                    bool(option_types.of(parent_option).visible_if_keys)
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
        field = option_types.of(option).build_field(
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
    option_types.run_cross_value_checks(
        visible_options, serializer.validated_data, stored
    )
    # What the field cannot see, such as the database, its type checks.
    option_types.run_value_checks(options, serializer.validated_data)

    values = strip_hidden_options(
        options, strip_non_input_options(options, attributes), hidden
    )
    # Values whose field cleans them are stored cleaned, so that consumers
    # such as a provider's automation get the checked shape.
    for name, field in serializer.fields.items():
        if option_types.of(options[name]).stores_cleaned and name in values:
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
        if option_types.of(options.get(key)).takes_input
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
