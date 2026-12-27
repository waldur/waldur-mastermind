"""A SLURM periodic usage policy as an offering template holds it.

Marketplace's offering templates call these through
``marketplace.hooks.PolicyProvider``: they may not import this app.

A template is portable -- a preset file, a document posted to another
deployment, a copy saved from an offering -- so it holds only what means the
same anywhere: the policy's settings, and its component limits keyed by
component type. It holds no UUID, scope, creator or firing state, no
organization groups (this portal's own; ``apply_to_all`` is kept) and no
action options. The one action that needs options, ``notify_external_user``,
names a person by e-mail address, so a template may not hold it either: it is
never carried, and so never compared by ``template_diff``.

``apply_to_all`` must be stated: left to its default, a hand-written template
would create a policy that applies to nobody without saying so. Its period
follows the limit_period of the template's limit-based components, by the
rule the policy API applies (``serializers.period_for_limit_periods``).
"""

import copy

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.enums import BillingTypes

from . import handlers, models, policy_events, utils
from .serializers import (
    SlurmPeriodicUsagePolicySerializer,
    _validate_owned_scope,
    period_for_limit_periods,
)

# The policy's own settings a template holds, as the policy API names them.
TEMPLATE_FIELDS = (
    "actions",
    "period",
    "apply_to_all",
    "limit_type",
    "tres_billing_enabled",
    "tres_billing_weights",
    "carryover_factor",
    "grace_ratio",
    "carryover_enabled",
    "raw_usage_reset",
    "qos_strategy",
)
COMPONENT_LIMITS = "component_limits_set"
# Actions whose options name a person.
PERSONAL_ACTIONS = frozenset({"notify_external_user"})

APPLIES_TO_NOBODY = _(
    "The usage policy applies to no organization until organization groups "
    "are added to it, or it is applied to all."
)


def _refuse_unknown(data, fields) -> None:
    # A key a template does not hold, such as organization_groups or options,
    # is refused rather than dropped.
    if isinstance(data, dict):
        unknown = sorted(set(data) - set(fields))
        if unknown:
            raise serializers.ValidationError(
                {
                    key: [_("An offering template does not hold this field.")]
                    for key in unknown
                }
            )


class TemplateComponentLimitSerializer(serializers.Serializer):
    type = serializers.CharField(max_length=100)
    limit = serializers.IntegerField(min_value=0)

    def to_internal_value(self, data):
        _refuse_unknown(data, self.fields)
        return super().to_internal_value(data)


class TemplatePolicySerializer(serializers.ModelSerializer):
    component_limits_set = TemplateComponentLimitSerializer(many=True, required=False)
    apply_to_all = serializers.BooleanField(
        required=True,
        help_text="Whether the policy applies to every organization; without "
        "it, to none until organization groups are added.",
    )

    # Django model nested Meta class.
    class Meta:  # ty: ignore[incompatible-attribute-override]
        model = models.SlurmPeriodicUsagePolicy
        fields = (*TEMPLATE_FIELDS, COMPONENT_LIMITS)

    def to_internal_value(self, data):
        _refuse_unknown(data, self.fields)
        return super().to_internal_value(data)

    def validate_actions(self, value):
        actions = [name for name in (value or "").split(",") if name]
        if not actions:
            raise serializers.ValidationError(_("Name at least one action."))
        personal = sorted(set(actions) & PERSONAL_ACTIONS)
        if personal:
            raise serializers.ValidationError(
                _(
                    "%(actions)s needs an address in its options; an offering "
                    "template carries no people."
                )
                % {"actions": ", ".join(personal)}
            )
        unavailable = sorted(set(actions) - self.Meta.model.available_actions)
        if unavailable:
            raise serializers.ValidationError(
                _("Unavailable actions: %(actions)s.")
                % {"actions": ", ".join(unavailable)}
            )
        return ",".join(sorted(set(actions)))


def check_template_policy(data, components: list[dict]) -> dict:
    """The policy section of a template, every setting filled in: what is
    left out takes the policy's default, and the period the one the
    template's limit-based components set. Refuses what a template may not
    hold, a period the components disagree with, and a limit on a component
    the template does not have."""
    serializer = TemplatePolicySerializer(data=data)
    serializer.is_valid(raise_exception=True)
    validated = dict(serializer.validated_data)
    component_types = {
        str(component["type"]) for component in components if component.get("type")
    }
    limit_periods = {
        str(component["limit_period"])
        for component in components
        if component.get("billing_type") == BillingTypes.LIMIT
        and component.get("limit_period")
    }
    period = period_for_limit_periods(
        limit_periods, validated.get("period"), creating=True
    )
    if period is not None:
        validated["period"] = period
    limits = validated.pop(COMPONENT_LIMITS, None) or []
    types = [limit["type"] for limit in limits]
    if len(types) != len(set(types)):
        raise serializers.ValidationError(
            {COMPONENT_LIMITS: [_("A component is limited twice.")]}
        )
    unknown = sorted(set(types) - component_types)
    if unknown:
        raise serializers.ValidationError(
            {
                COMPONENT_LIMITS: [
                    _("The template has no component %(types)s.")
                    % {"types": ", ".join(unknown)}
                ]
            }
        )
    # The model fills in the defaults of what was left out.
    policy = models.SlurmPeriodicUsagePolicy(**validated)
    section = {field: getattr(policy, field) for field in TEMPLATE_FIELDS}
    section[COMPONENT_LIMITS] = sorted(
        ({"type": limit["type"], "limit": limit["limit"]} for limit in limits),
        key=lambda limit: limit["type"],
    )
    return section


def template_policy(offering) -> dict | None:
    """The offering's SLURM periodic usage policy as a template holds it, or
    None. Actions a template may not hold are left out, and so is a policy
    that has no other action."""
    policy = models.SlurmPeriodicUsagePolicy.objects.filter(scope=offering).first()
    if policy is None:
        return None
    actions = sorted(
        {
            name
            for name in (policy.actions or "").split(",")
            if name and name not in PERSONAL_ACTIONS
        }
    )
    if not actions:
        return None
    section = {field: getattr(policy, field) for field in TEMPLATE_FIELDS}
    section["actions"] = ",".join(actions)
    section[COMPONENT_LIMITS] = _limits(policy)
    return section


@transaction.atomic
def create_template_policy(offering, section: dict, user, request) -> list[str]:
    """Create the policy a template holds for an offering created from it,
    in the caller's transaction; return warnings for the creator.

    Who may configure the offering's policies through the policy API -- staff
    or an owner of its organization -- may create one here; anyone else is
    refused, and with them the offering.
    """
    _validate_owned_scope(request, offering)
    policy = _create_policy(offering, section, user)
    return [] if policy.apply_to_all else [str(APPLIES_TO_NOBODY)]


def _create_policy(offering, section: dict, user):
    fields = {field: section[field] for field in TEMPLATE_FIELDS if field in section}
    policy = models.SlurmPeriodicUsagePolicy.objects.create(
        scope=offering, created_by=user, **fields
    )
    _create_limits(policy, offering, section)
    if user is not None:
        policy_events.emit_policy_event(
            user, policy, EventType.POLICY_CREATED, "created"
        )
    return policy


def _create_limits(policy, offering, section: dict) -> None:
    for limit in section.get(COMPONENT_LIMITS) or []:
        component = offering.components.filter(type=limit["type"]).first()
        if component is None:
            raise serializers.ValidationError(
                {
                    COMPONENT_LIMITS: [
                        _("The offering has no component %(type)s.")
                        % {"type": limit["type"]}
                    ]
                }
            )
        models.OfferingComponentLimit.objects.create(
            policy=policy, component=component, limit=limit["limit"]
        )


def _limits(policy) -> list[dict]:
    return sorted(
        (
            {"type": limit.component.type, "limit": limit.limit}
            for limit in policy.component_limits_set.select_related("component")
        ),
        key=lambda limit: limit["type"],
    )


@transaction.atomic
def put_template_policy(offering, section: dict, user=None) -> str:
    """Give the offering the policy ``section`` holds, as the deployment does
    from its offering catalog: no one's permission is checked. ``section`` is
    as ``check_template_policy`` returns it.

    An offering without a policy gets one. An offering with one has its
    settings and component limits replaced by the section's, as an edit
    through the policy API would, lifting what removed SLURM actions held.
    What a template does not hold stays: organization groups, and actions
    that name a person with their options. Events are logged only for a
    ``user``, who is named on them. Returns created, updated or unchanged.
    """
    policy = models.SlurmPeriodicUsagePolicy.objects.filter(scope=offering).first()
    if policy is None:
        _create_policy(offering, section, user)
        return "created"
    fields = {field: section[field] for field in TEMPLATE_FIELDS if field in section}
    if "actions" in fields:
        kept = [
            name
            for name in (policy.actions or "").split(",")
            if name in PERSONAL_ACTIONS
        ]
        fields["actions"] = ",".join(
            [name for name in fields["actions"].split(",") if name] + kept
        )
    limits = sorted(
        (
            {"type": limit["type"], "limit": limit["limit"]}
            for limit in section.get(COMPONENT_LIMITS) or []
        ),
        key=lambda limit: limit["type"],
    )
    changes = [
        field for field, value in fields.items() if getattr(policy, field) != value
    ]
    if limits != _limits(policy):
        changes.append(COMPONENT_LIMITS)
    if not changes:
        return "unchanged"
    previous = copy.copy(policy)
    for field, value in fields.items():
        setattr(policy, field, value)
    policy.save()
    policy.component_limits_set.all().delete()
    _create_limits(policy, offering, section)
    # What the policy API does on an edit: lift what removed SLURM actions
    # held, and release resources the policy no longer covers.
    SlurmPeriodicUsagePolicySerializer.lift_removed_slurm_actions(previous, policy)
    if previous.apply_to_all != policy.apply_to_all:
        handlers.release_uncovered_slurm_resources(
            [policy.uuid], utils.uuid_hex(policy)
        )
    if user is not None:
        policy_events.emit_policy_event(
            user, policy, EventType.POLICY_UPDATED, "updated", ", ".join(changes)
        )
    return "updated"


def may_see_template_policy(request, offering) -> bool:
    """Whether the caller may see the offering's policy as the policy API
    lets them configure it: staff or an owner of its organization."""
    try:
        _validate_owned_scope(request, offering)
    except serializers.ValidationError:
        return False
    return True
