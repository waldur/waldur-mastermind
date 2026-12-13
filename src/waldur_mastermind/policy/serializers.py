import copy
import datetime
import decimal
import json
import logging
from typing import cast

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema_field
from rest_framework import exceptions, serializers

from waldur_core.core import access
from waldur_core.core import serializers as core_serializers
from waldur_core.logging.enums import ObservableObjectType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import check_pat_binding, has_permission
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure.managers import filter_queryset_for_user
from waldur_mastermind.invoices import compensations as invoices_compensations
from waldur_mastermind.invoices.models import CustomerCredit, PeriodMixin, ProjectCredit
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.policy.policy_actions import (
    POLICY_ACTIONS,
    SLURM_FLAG_ACTIONS,
    _filter_resources_by_scope,
    lift_slurm_actions,
)

from . import models, utils
from .models import LIMIT_PERIOD_TO_POLICY_PERIOD
from .structures import EvaluationTriggers, PolicyGates
from .utils import reconcile_idempotent_actions, system_actor_event_context

logger = logging.getLogger(__name__)


class PolicySerializer(serializers.HyperlinkedModelSerializer):
    scope_name = serializers.CharField(read_only=True, source="scope.name")
    scope_uuid = serializers.UUIDField(read_only=True, source="scope.uuid")
    created_by_full_name = serializers.CharField(
        read_only=True, source="created_by.full_name"
    )
    created_by_username = serializers.CharField(
        read_only=True, source="created_by.username"
    )
    has_fired = serializers.BooleanField(read_only=True)
    fired_datetime = serializers.DateTimeField(read_only=True)
    affected_resources_count = serializers.SerializerMethodField()

    def get_affected_resources_count(self, instance) -> int:
        if not instance.has_fired:
            return 0
        actions = set((instance.actions or "").split(","))
        qs = resources_models.Resource.objects.exclude(
            state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING)
        )
        qs = _filter_resources_by_scope(qs, instance)
        if qs is None:
            return 0

        # Filter by user visibility to prevent information disclosure.
        # Non-staff users should only see counts of resources they have access to.
        request = self.context.get("request")
        if request and request.user and not request.user.is_staff:
            qs = filter_queryset_for_user(qs, request.user)

        q = Q()
        if "request_pausing" in actions:
            q |= Q(paused=True, offering__plugin_options__supports_pausing=True)
        if "request_downscaling" in actions:
            q |= Q(
                downscaled=True,
                offering__plugin_options__supports_downscaling=True,
            )
        if "restrict_members" in actions:
            q |= Q(
                restrict_member_access=True,
                offering__plugin_options__service_provider_can_create_offering_user=True,
            )
        if not q:
            return 0
        return qs.filter(q).count()

    def validate_actions(self, value):
        if not value:
            return

        actions = set(value.split(","))
        if actions - self.Meta.model.available_actions:
            raise ValidationError(
                _("%(value)s includes unavailable actions."),
                params={"value": value},
            )

        return value

    def validate_options(self, options):
        if not options:
            return {}

        # Handle case where options might be passed as a string (JSON string)
        if isinstance(options, str):
            try:
                options = json.loads(options)
            except json.JSONDecodeError:
                raise ValidationError(_("Options must be a valid JSON object."))

        # Ensure options is a dictionary
        if not isinstance(options, dict):
            raise ValidationError(_("Options must be a dictionary."))

        for key, value in options.items():
            validator = getattr(POLICY_ACTIONS[key], "options_validator", None)
            if validator:
                if not validator(options[key]):
                    raise ValidationError(f"Options for {key} are invalid.")

        return options

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)

    def save(self, **kwargs):
        previous = self._stored_version()
        policy = super().save(**kwargs)

        if policy.is_triggered():
            if previous is not None and previous.has_fired:
                self._apply_edit(previous, policy)
            elif not policy.has_fired:
                policy.has_fired = True
                policy.fired_datetime = timezone.now()
                policy.save()
                logger.info(
                    "Policy %s has fired.",
                    policy.uuid.hex,
                )

                # Execute actions after the transaction is committed to ensure
                # the policy exists in the database when Celery tasks run
                def execute_actions():
                    # Attribute the policy-driven events (and the resource saves
                    # they trigger) to the system robot rather than the user whose
                    # request saved the policy.
                    with system_actor_event_context(
                        trigger=EvaluationTriggers.POLICY_SAVED,
                        trigger_object_uuid=policy.uuid.hex,
                    ):
                        for action in policy.get_immediate_actions():
                            action.method(policy)
                            logger.info(
                                "%s action of policy %s has been triggered.",
                                action.method.__name__,
                                policy.uuid.hex,
                            )

                transaction.on_commit(execute_actions)
        else:
            # Policy is not triggered - reset has_fired if it was previously fired
            if policy.has_fired:
                policy.has_fired = False
                # Keep fired_datetime as a record of last state change
                # This preserves the timestamp for auditing purposes
                policy.save()
                logger.info(
                    "Policy %s has been reset (no longer triggered).",
                    policy.uuid.hex,
                )
                # What the policy did was done by its version before the edit:
                # its actions, on its scope and resource (#940).
                fired = previous if previous is not None else policy

                # Execute reset actions after transaction commit
                def execute_reset_actions():
                    with system_actor_event_context(
                        trigger=EvaluationTriggers.POLICY_SAVED,
                        trigger_object_uuid=policy.uuid.hex,
                    ):
                        for action in fired.get_all_actions():
                            if action.reset_method:
                                action.reset_method(fired)
                                logger.info(
                                    "Reset method %s of policy %s has been executed.",
                                    action.reset_method.__name__,
                                    policy.uuid.hex,
                                )

                transaction.on_commit(execute_reset_actions)

        return policy

    def _stored_version(self):
        """The policy as stored before this save, or None on create.

        `has_fired` and `fired_datetime` are re-read: an evaluation may have
        fired or reset the policy since the request loaded it, and the save
        writes both back.
        """
        if self.instance is None:
            return None
        self.instance.refresh_from_db(fields=["has_fired", "fired_datetime"])
        return copy.copy(self.instance)

    @staticmethod
    def _apply_edit(previous, policy):
        """Bring the resources in line with an edit of a fired policy.

        A policy fired before the save and still triggered after it crosses no
        limit, so neither the fire nor the reset path runs. Without this, an
        action added by the edit waited for the periodic sweep, and an action
        removed by it was never reset: its flag stayed set with no policy
        owning it (#940).

        The removed actions are reset as the policy was: its old actions on its
        old scope and resource. A flag stays while another firing policy, or
        the edited policy on its new scope, still wants it
        (`_resources_locked_by_other_policies`). Then the sweep's own step
        applies the current actions (`utils.reconcile_idempotent_actions`),
        skipping resources already in that state. Like the sweep, it runs only
        the resource-state toggles: one-shot actions such as `notify_*` or
        `terminate_resources` run when the policy next fires.
        """
        old_actions = {name for name in previous.actions.split(",") if name}
        new_actions = {name for name in policy.actions.split(",") if name}
        moved = (previous.scope_id, getattr(previous, "resource_id", None)) != (
            policy.scope_id,
            getattr(policy, "resource_id", None),
        )
        if not moved and old_actions == new_actions:
            return
        removed = old_actions if moved else old_actions - new_actions
        resets = [
            POLICY_ACTIONS[name]
            for name in sorted(removed)
            if name in POLICY_ACTIONS and POLICY_ACTIONS[name].reset_method
        ]

        def execute_changes():
            with system_actor_event_context(
                trigger=EvaluationTriggers.POLICY_SAVED,
                trigger_object_uuid=policy.uuid.hex,
            ):
                for action in resets:
                    action.reset_method(previous)
                    logger.info(
                        "Reset method %s of edited policy %s has been executed.",
                        action.reset_method.__name__,
                        policy.uuid.hex,
                    )
                reconcile_idempotent_actions(policy)

        transaction.on_commit(execute_changes)

    class Meta:
        fields = (
            "uuid",
            "url",
            "scope",
            "scope_name",
            "scope_uuid",
            "actions",
            "created",
            "created_by_full_name",
            "created_by_username",
            "has_fired",
            "fired_datetime",
            "options",
            "affected_resources_count",
        )
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
            "scope": {
                "lookup_field": "uuid",
                "view_name": "marketplace-provider-offering-detail",
            },
        }


class PolicyTriggerStatusSerializer(serializers.Serializer):
    """Whether an estimated-cost policy fires right now, and why."""

    gate = serializers.ChoiceField(
        choices=PolicyGates.CHOICES,
        help_text=(
            "Which check decided. Not firing: cost_below_limit (current_cost is at or below limit_cost). Firing: cost_over_limit (current_cost, the cost after credit, is over the limit); no_credit (current_cost is over the limit and no credit applies); credit_ignored (current_cost is over the limit and the policy does not take credit into account). The credit left is not compared with the limit. held_by_project_credit, held_by_customer_credit and credit_exhausted are no longer returned; they remain in the enum for clients that still handle them. Clients word the explanation themselves from this value and those figures."
        ),
    )
    triggered = serializers.BooleanField(
        help_text=(
            "Whether the policy fires on the current figures. This is the evaluation now; has_fired is the stored state of the last evaluation that ran its actions, and the two can differ until the next one."
        )
    )
    credit_value_compared = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        allow_null=True,
        help_text=(
            "Deprecated: always null. The policy no longer compares the credit balance with limit_cost."
        ),
    )


class PolicyCostBreakdownSerializer(serializers.Serializer):
    """What current_cost is made of: cost_before_credit - credit_drawn -
    credit_pending."""

    cost_before_credit = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="The invoiced cost within the policy's period before any credit, tax included.",
    )
    credit_drawn = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Credit compensation already written on the period's invoices. 0 for a policy that does not take credit into account, which counts the cost credit paid as well.",
    )
    credit_pending = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="Credit the current month will still draw that is not written yet. 0 for a policy that does not take credit into account.",
    )
    earlier_months = serializers.DecimalField(
        max_digits=16,
        decimal_places=2,
        help_text="The part of current_cost from months before the current one. 0 for a one-month period. For a policy that takes credit into account, credit added now pays only the current month, so this part stays until those months are paid; see ProjectCredit.pay_earlier_invoices. A policy that does not take credit into account counts this part in full, whatever credit paid.",
    )


class EstimatedCostPolicySerializer(
    core_serializers.RestrictedSerializerMixin, PolicySerializer
):
    period_name = serializers.CharField(read_only=True, source="get_period_display")
    current_cost = serializers.SerializerMethodField()
    cost_breakdown = serializers.SerializerMethodField()
    eta_days = serializers.SerializerMethodField()
    eta_date = serializers.SerializerMethodField()
    trigger_status = serializers.SerializerMethodField()

    class Meta(PolicySerializer.Meta):
        fields = PolicySerializer.Meta.fields + (
            "limit_cost",
            "period",
            "period_name",
            "current_cost",
            "cost_breakdown",
            "eta_days",
            "eta_date",
            "trigger_status",
        )

    @extend_schema_field(PolicyTriggerStatusSerializer)
    def get_trigger_status(self, instance) -> dict:
        """Whether the policy fires right now, and which check decided.

        Built from the policy's own `evaluate()`, so it cannot disagree with
        `is_triggered()`; clients should not derive the gate from current_cost
        and the credit fields themselves. The evaluation is shared with
        current_cost (see `_decision_for`), and skipped by a `?field=` that
        leaves this out.
        """
        decision = self._decision_for(instance)
        return PolicyTriggerStatusSerializer(
            {
                "gate": decision.gate,
                "triggered": decision.triggered,
                "credit_value_compared": decision.credit_value_compared,
            }
        ).data

    @extend_schema_field(
        serializers.DecimalField(
            max_digits=16,
            decimal_places=2,
            help_text=(
                "The cost this policy compares against limit_cost right now: the period's invoice total, less the credit already applied and the credit still to be drawn, or the full cost for a policy that does not take credit into account. Do not re-derive it — only the server can simulate the pending draw, and a figure computed from the invoice alone will not match what the policy evaluates."
            ),
        )
    )
    def get_current_cost(self, instance) -> decimal.Decimal:
        """The cost the policy compares against `limit_cost` right now.

        Clients showing saturation must not re-derive this: the figure is the
        period's invoice total less the credit still to be drawn, and only the
        server can simulate the latter. Pass `?field=` without `current_cost`
        to skip the simulation on requests that do not need it.
        """
        # trigger_status evaluates the policy anyway, and the evaluated cost is
        # this figure, so read it from there instead of aggregating the
        # invoices twice. Without trigger_status, skip the credit-balance
        # queries the evaluation would add.
        if "trigger_status" in self.fields:
            return self._decision_for(instance).evaluated_cost
        # Building a MonthlyCompensation costs two queries before it is asked
        # anything, so skip it for policies that deduct no credit.
        compensation = (
            self._compensation_for(instance)
            if instance.uses_credit_compensation
            else None
        )
        return instance.get_current_cost(compensation)

    @extend_schema_field(PolicyCostBreakdownSerializer)
    def get_cost_breakdown(self, instance) -> dict:
        """The parts current_cost is made of, so clients can show where the
        figure comes from without re-deriving it. Shares the response's
        MonthlyCompensation, and is skipped by a `?field=` that leaves it out.
        """
        compensation = (
            self._compensation_for(instance)
            if instance.uses_credit_compensation
            else None
        )
        breakdown = instance.get_cost_breakdown(compensation)
        return PolicyCostBreakdownSerializer(
            {
                "cost_before_credit": breakdown.cost_before_credit,
                "credit_drawn": breakdown.credit_drawn,
                "credit_pending": breakdown.credit_pending,
                "earlier_months": breakdown.earlier_months,
            }
        ).data

    @extend_schema_field(
        serializers.IntegerField(
            allow_null=True,
            help_text=(
                "Days until the policy fires, or null when no projection exists. 0 means the threshold is already crossed and the policy is triggered — measured, not projected. Null must be rendered as no date, never as 'now': it is the common case, and it is also what an unprojectable or more-than-a-year-away policy reports. Nothing is projected beyond 365 days, because the rate comes from the current month's spend."
            ),
        )
    )
    def get_eta_days(self, instance) -> int | None:
        """Days until the policy crosses `limit_cost`; null when unprojectable.

        0 means the limit is already exceeded. Null is the common case and must
        be rendered as "no date", never as "now": the projection needs both the
        gross cost and the credit still to be drawn, and a client holding only
        their difference cannot derive it — waldur/waldur-homeport#244 is what
        happens when one tries. Costs the same simulation as `current_cost`, so
        it is excluded by the same `?field=` as that one.
        """
        # Memoised per response: `eta_date` is the same projection formatted,
        # and the simulation behind it is the expensive part.
        cache = self.context.setdefault("_policy_eta_cache", {})
        key = (type(instance).__name__, instance.pk)
        if key not in cache:
            compensation = (
                self._compensation_for(instance)
                if instance.uses_credit_compensation
                else None
            )
            cache[key] = instance.get_eta_days(compensation)
        return cache[key]

    @extend_schema_field(
        serializers.DateField(
            allow_null=True,
            help_text=(
                "eta_days as a calendar date, so clients do not each re-derive it. Null whenever eta_days is null; today when eta_days is 0."
            ),
        )
    )
    def get_eta_date(self, instance) -> datetime.date | None:
        """`eta_days` as a date, so clients do not each re-derive the calendar."""
        eta_days = self.get_eta_days(instance)
        if eta_days is None:
            return None
        return datetime.date.today() + datetime.timedelta(days=eta_days)

    def _decision_for(self, instance):
        """The policy's own evaluation, once per policy per response."""
        cache = self.context.setdefault("_policy_decision_cache", {})
        key = (type(instance).__name__, instance.pk)
        if key not in cache:
            compensation = (
                self._compensation_for(instance)
                if instance.uses_credit_compensation
                else None
            )
            cache[key] = instance.evaluate(compensation=compensation)
        return cache[key]

    def _compensation_for(self, instance):
        """One MonthlyCompensation per customer, shared across the response."

        Serializing a list of policies for one customer would otherwise re-run
        the same simulation for every row.
        """
        customer = getattr(instance.scope, "customer", instance.scope)
        cache = self.context.setdefault("_monthly_compensations", {})
        if customer.id not in cache:
            # Restored, as the policy's own simulation is (see
            # `EstimatedCostPolicyMixin._live_balance`), so the figures served
            # here match what `is_triggered` evaluates.
            cache[customer.id] = invoices_compensations.MonthlyCompensation(
                customer, restore_written=True
            )
        return cache[customer.id]


# Who ProjectEstimatedCostPolicySerializer.validate_scope lets name a project:
# an owner of its organization, or staff. Change the two together.
CONFIGURES_PROJECT_POLICY = access.role(structure_permissions.OWNER_ROLES, via="scope")


def _validate_owned_scope(request, scope):
    """Let staff, or an owner of the scope's organization, configure a policy
    on it, within the token's limits as for updating the policy."""
    try:
        structure_permissions.is_owner(request, None, obj=scope)
    except exceptions.PermissionDenied:
        raise serializers.ValidationError(
            _("User is not allowed to configure policies.")
        )
    return scope


class ProjectEstimatedCostPolicySerializer(
    core_serializers.AugmentedSerializerMixin, EstimatedCostPolicySerializer
):
    class Meta(EstimatedCostPolicySerializer.Meta):
        model = models.ProjectEstimatedCostPolicy
        view_name = "marketplace-project-estimated-cost-policy-detail"
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
            },
            "scope": {"lookup_field": "uuid", "view_name": "project-detail"},
        }
        fields = EstimatedCostPolicySerializer.Meta.fields + (
            "project_credit",
            "customer_credit",
            "resource",
            "resource_name",
            "use_credit",
        )

    project_credit = serializers.SerializerMethodField()
    customer_credit = serializers.SerializerMethodField()
    resource = serializers.SlugRelatedField(
        slug_field="uuid",
        queryset=resources_models.Resource.objects.all(),
        allow_null=True,
        required=False,
    )
    resource_name = serializers.CharField(read_only=True, source="resource.name")

    def validate(self, attrs):
        attrs = super().validate(attrs)

        resource = (
            attrs.get("resource")
            if "resource" in attrs
            else (self.instance.resource if self.instance else None)
        )
        if resource is None:
            return attrs

        scope = attrs.get("scope") or (self.instance.scope if self.instance else None)
        if scope is not None and resource.project_id != scope.id:
            raise serializers.ValidationError(
                {"resource": _("Resource must belong to the selected project.")}
            )

        # Only reject a terminated resource when it is being (re)assigned.
        if "resource" in attrs and resource.state in (
            ResourceStates.TERMINATED,
            ResourceStates.TERMINATING,
        ):
            raise serializers.ValidationError(
                {"resource": _("Cannot scope a policy to a terminated resource.")}
            )

        actions = attrs.get("actions")
        if actions is None and self.instance:
            actions = self.instance.actions
        action_set = set((actions or "").split(","))
        if "block_creation_of_new_resources" in action_set:
            raise serializers.ValidationError(
                {
                    "actions": _(
                        "block_creation_of_new_resources cannot be used with a "
                        "resource-scoped policy."
                    )
                }
            )

        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)

        request = self.context.get("request")
        user = getattr(request, "user", None)
        if user is None or user.is_staff or user.is_support:
            return data

        # Project roles can list project policies, but the organization's
        # credit describes the whole organization, so it stays with owners and
        # with roles that may view its accounting, as on ProjectCredit
        # (invoices.serializers.ProjectCreditSerializer).
        customer = instance.scope.customer
        cache = self.context.setdefault("_owner_access_cache", {})
        if customer.id not in cache:
            # A token's bindings apply to the owner role too: one bound to a
            # project does not reach its organization's money.
            cache[customer.id] = (
                structure_permissions._has_owner_access(user, customer)
                and check_pat_binding(request, customer)
            ) or has_permission(
                request, PermissionEnum.VIEW_CUSTOMER_ACCOUNTING, customer
            )
        if cache[customer.id]:
            return data

        data.pop("customer_credit", None)
        return data

    def get_project_credit(self, instance) -> str | None:
        project = cast(structure_models.Project, instance.scope)
        try:
            return ProjectCredit.objects.get(project=project).value
        except ProjectCredit.DoesNotExist:
            return None

    def get_customer_credit(self, instance) -> str | None:
        customer: structure_models.Customer = instance.scope.customer
        try:
            return CustomerCredit.objects.get(customer=customer).value
        except CustomerCredit.DoesNotExist:
            return None

    def validate_scope(self, scope):
        if not scope:
            return

        # Check if scope is a terminated project
        if scope._meta.model_name == "project" and getattr(scope, "is_removed", False):
            raise serializers.ValidationError(
                _("Cannot create policies for terminated projects.")
            )

        return _validate_owned_scope(self.context["request"], scope)


# Who CustomerEstimatedCostPolicySerializer.validate_scope lets name an
# organization: staff only. Change the two together.
CONFIGURES_CUSTOMER_POLICY = access.staff()


class CustomerEstimatedCostPolicySerializer(
    core_serializers.AugmentedSerializerMixin, EstimatedCostPolicySerializer
):
    class Meta(EstimatedCostPolicySerializer.Meta):
        model = models.CustomerEstimatedCostPolicy
        view_name = "marketplace-customer-estimated-cost-policy-detail"
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-customer-estimated-cost-policy-detail",
            },
            "scope": {"lookup_field": "uuid", "view_name": "customer-detail"},
        }
        fields = EstimatedCostPolicySerializer.Meta.fields + ("customer_credit",)

    customer_credit = serializers.SerializerMethodField()

    def get_customer_credit(self, instance) -> str | None:
        customer = cast(structure_models.Customer, instance.scope)
        try:
            return CustomerCredit.objects.get(customer=customer).value
        except CustomerCredit.DoesNotExist:
            return None

    def validate_scope(self, scope):
        if not scope:
            return

        user = self.context["request"].user

        if user.is_staff:
            return scope

        raise serializers.ValidationError(
            _("User is not allowed to configure policies.")
        )


# Who OfferingPolicySerializerMixin.validate_scope lets name an offering: an
# owner of its organization, or staff. Change the two together.
CONFIGURES_OFFERING_POLICY = access.role(structure_permissions.OWNER_ROLES, via="scope")


class OfferingPolicySerializerMixin(core_serializers.AugmentedSerializerMixin):
    organization_groups = serializers.HyperlinkedRelatedField(
        queryset=structure_models.OrganizationGroup.objects.all(),
        view_name="organization-group-detail",
        lookup_field="uuid",
        many=True,
        required=False,
        allow_empty=True,
    )
    apply_to_all = serializers.BooleanField(
        default=False,
        help_text="If True, policy applies to all customers. "
        "Mutually exclusive with organization_groups.",
    )

    def validate(self, attrs):
        attrs = super().validate(attrs)

        # Check for new policies and updates
        apply_to_all = attrs.get("apply_to_all", False)
        organization_groups = attrs.get("organization_groups", [])

        # For existing instances, check current values if not provided
        if self.instance and "apply_to_all" not in attrs:
            apply_to_all = self.instance.apply_to_all
        if self.instance and "organization_groups" not in attrs:
            organization_groups = list(self.instance.organization_groups.all())

        # Check mutual exclusivity
        if apply_to_all and organization_groups:
            raise serializers.ValidationError(
                "Cannot set apply_to_all=True when organization_groups are specified. "
                "Choose one approach: either apply_to_all or specific organization_groups."
            )

        # Ensure at least one is set
        if not apply_to_all and not organization_groups:
            raise serializers.ValidationError(
                "Must either set apply_to_all=True or specify organization_groups."
            )

        return attrs

    def validate_scope(self, scope):
        if not scope:
            return

        return _validate_owned_scope(self.context["request"], scope)

    class Meta:
        fields = ("organization_groups", "apply_to_all")
        extra_kwargs = {
            "organization_groups": {
                "lookup_field": "uuid",
                "view_name": "organization-group-detail",
            },
        }


class OfferingEstimatedCostPolicySerializer(
    OfferingPolicySerializerMixin, EstimatedCostPolicySerializer
):
    period_name = serializers.CharField(read_only=True, source="get_period_display")

    class Meta(EstimatedCostPolicySerializer.Meta):
        fields = (
            EstimatedCostPolicySerializer.Meta.fields
            + OfferingPolicySerializerMixin.Meta.fields
            + ("period", "period_name")
        )
        model = models.OfferingEstimatedCostPolicy
        view_name = "marketplace-offering-estimated-cost-policy-detail"
        extra_kwargs = EstimatedCostPolicySerializer.Meta.extra_kwargs
        extra_kwargs.update(OfferingPolicySerializerMixin.Meta.extra_kwargs)


class NestedOfferingComponentLimitSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source="component.type")

    class Meta:
        model = models.OfferingComponentLimit
        fields = ("type", "limit")


class OfferingUsagePolicySerializer(OfferingPolicySerializerMixin, PolicySerializer):
    component_limits_set = NestedOfferingComponentLimitSerializer(many=True)
    period_name = serializers.CharField(read_only=True, source="get_period_display")

    class Meta(PolicySerializer.Meta):
        fields = (
            PolicySerializer.Meta.fields
            + OfferingPolicySerializerMixin.Meta.fields
            + ("component_limits_set", "period", "period_name")
        )
        model = models.OfferingUsagePolicy
        view_name = "marketplace-offering-usage-policy-detail"
        extra_kwargs = EstimatedCostPolicySerializer.Meta.extra_kwargs
        extra_kwargs.update(OfferingPolicySerializerMixin.Meta.extra_kwargs)

    def _create_or_update(self, policy, component_limits):
        if component_limits is None:
            return

        # Validate duplicates within payload: only one limit per component type
        keys = [cl.get("component", {}).get("type") for cl in component_limits]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError(
                _("Duplicate component limits for the same component.")
            )

        offering = policy.scope
        models.OfferingComponentLimit.objects.filter(policy=policy).delete()

        for component_limit in component_limits:
            component_type = component_limit["component"]["type"]
            limit = component_limit["limit"]
            component = offering.components.filter(type=component_type).first()

            if not component:
                raise ValidationError(
                    f"Offering has not component with type {component_type}."
                )

            models.OfferingComponentLimit.objects.create(
                policy=policy, component=component, limit=limit
            )

    @transaction.atomic
    def create(self, validated_data):
        component_limits = validated_data.pop("component_limits_set", None)
        policy = super().create(validated_data)
        self._create_or_update(policy, component_limits)
        return policy

    @transaction.atomic
    def update(self, policy, validated_data):
        component_limits = validated_data.pop("component_limits_set", None)
        self._create_or_update(policy, component_limits)
        return super().update(policy, validated_data)


class NestedCustomerUsagePolicyComponentSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source="component.type", read_only=True)
    period_name = serializers.CharField(read_only=True, source="get_period_display")
    component = serializers.UUIDField(source="component.uuid")

    class Meta:
        model = models.CustomerUsagePolicyComponent
        fields = ("type", "limit", "period", "period_name", "component")


class CustomerComponentUsagePolicySerializer(PolicySerializer):
    component_limits_set = NestedCustomerUsagePolicyComponentSerializer(many=True)

    class Meta(PolicySerializer.Meta):
        fields = PolicySerializer.Meta.fields + ("component_limits_set",)
        model = models.CustomerComponentUsagePolicy
        extra_kwargs = {
            "url": {
                "lookup_field": "uuid",
                "view_name": "marketplace-customer-component-usage-policy-detail",
            },
            "scope": {"lookup_field": "uuid", "view_name": "customer-detail"},
        }

    def _create_or_update(self, policy, component_limits):
        if component_limits is None:
            return

        # Validate duplicates within payload: only one limit per component and period
        keys = [
            (cl.get("component", {}).get("uuid"), cl.get("period"))
            for cl in component_limits
        ]
        if len(keys) != len(set(keys)):
            raise serializers.ValidationError(
                _("Duplicate component limits for the same component and period.")
            )

        # Clear existing component limits for this policy
        models.CustomerUsagePolicyComponent.objects.filter(policy=policy).delete()

        for component_limit in component_limits:
            component_uuid = component_limit["component"]["uuid"]
            limit = component_limit["limit"]
            period = component_limit["period"]

            try:
                component = catalog_models.OfferingComponent.objects.get(
                    uuid=component_uuid
                )
            except catalog_models.OfferingComponent.DoesNotExist:
                raise serializers.ValidationError(
                    f"Component with uuid {component_uuid} does not exist."
                )

            # Validate billing type
            if component.billing_type not in (BillingTypes.USAGE, BillingTypes.LIMIT):
                raise serializers.ValidationError(
                    f"Component {component.type} has billing type {component.billing_type} which is not supported for usage policies. Only USAGE and LIMIT billing types are supported."
                )

            models.CustomerUsagePolicyComponent.objects.create(
                policy=policy, component=component, limit=limit, period=period
            )

    @transaction.atomic
    def create(self, validated_data):
        component_limits = validated_data.pop("component_limits_set", None)
        policy = super().create(validated_data)
        self._create_or_update(policy, component_limits)
        return policy

    @transaction.atomic
    def update(self, policy, validated_data):
        component_limits = validated_data.pop("component_limits_set", None)
        self._create_or_update(policy, component_limits)
        return super().update(policy, validated_data)


def period_for_limit_periods(limit_periods: set[str], period, creating: bool):
    """The period a SLURM periodic usage policy takes from the limit_period of
    its offering's limit-based components: derived when it is created without
    one, refused when it differs or when the components disagree. Returns the
    period, or None where the components set no rule."""
    if not limit_periods:
        return period
    if len(limit_periods) > 1:
        raise serializers.ValidationError(
            {
                "period": _(
                    "Offering has multiple limit-based components with "
                    "different limit_period values: %(periods)s. "
                    "All must use the same limit_period."
                )
                % {"periods": ", ".join(sorted(limit_periods))}
            }
        )

    limit_period = next(iter(limit_periods))
    expected_period = LIMIT_PERIOD_TO_POLICY_PERIOD.get(limit_period)
    if expected_period is None:
        return period

    if period is None and creating:
        # Auto-set period on create when not explicitly provided
        return expected_period
    if period is not None and period != expected_period:
        raise serializers.ValidationError(
            {
                "period": _(
                    "Period must match the offering component's limit_period "
                    "(%(limit_period)s). Expected %(expected)s, got %(actual)s."
                )
                % {
                    "limit_period": limit_period,
                    "expected": dict(PeriodMixin.Periods.CHOICES).get(expected_period),
                    "actual": dict(PeriodMixin.Periods.CHOICES).get(period),
                }
            }
        )
    return period


class SlurmPeriodicUsagePolicySerializer(OfferingUsagePolicySerializer):
    warnings = serializers.ListField(
        child=serializers.CharField(),
        read_only=True,
        required=False,
        help_text="Warnings about misconfiguration, e.g. missing site agent queue registration.",
    )

    class Meta(OfferingUsagePolicySerializer.Meta):
        model = models.SlurmPeriodicUsagePolicy
        view_name = "marketplace-slurm-periodic-usage-policy-detail"
        fields = OfferingUsagePolicySerializer.Meta.fields + (
            "limit_type",
            "tres_billing_enabled",
            "tres_billing_weights",
            "carryover_factor",
            "grace_ratio",
            "carryover_enabled",
            "raw_usage_reset",
            "qos_strategy",
            "warnings",
        )
        extra_kwargs = OfferingUsagePolicySerializer.Meta.extra_kwargs

    def save(self, **kwargs):
        previous = copy.copy(self.instance) if self.instance is not None else None
        previous_groups = (
            set(self.instance.organization_groups.values_list("pk", flat=True))
            if self.instance is not None
            else None
        )
        policy = super().save(**kwargs)
        if previous is not None:
            self._lift_removed_slurm_actions(previous, policy)
            # An edit of `apply_to_all` or the groups can drop resources from
            # the policy; it lifts the flags it set on them.
            groups = set(policy.organization_groups.values_list("pk", flat=True))
            if previous.apply_to_all != policy.apply_to_all or (
                previous_groups != groups
            ):
                from . import handlers

                handlers.release_uncovered_slurm_resources(
                    [policy.uuid], utils.uuid_hex(policy)
                )
        return policy

    @staticmethod
    def _lift_removed_slurm_actions(previous, policy):
        """Lift what the SLURM actions an edit removed were holding.

        They have no reset method, so the cost-policy edit path
        (`PolicySerializer._apply_edit`) cannot undo them. Moving the policy to
        another offering removes them all from the old one.
        """
        old_actions = {name for name in previous.actions.split(",") if name}
        new_actions = {name for name in policy.actions.split(",") if name}
        removed = (
            old_actions
            if previous.scope_id != policy.scope_id
            else old_actions - new_actions
        )
        removed &= set(SLURM_FLAG_ACTIONS.values())
        if not removed:
            return

        def lift():
            # The edit is already committed: a failure here is logged, never
            # turned into an error response for a save that succeeded.
            try:
                with system_actor_event_context(
                    trigger=EvaluationTriggers.POLICY_SAVED,
                    trigger_object_uuid=policy.uuid.hex,
                ):
                    lift_slurm_actions(previous, removed)
            except Exception:
                logger.exception(
                    "Failed to lift removed SLURM actions of policy %s",
                    policy.uuid.hex,
                )

        transaction.on_commit(lift)

    def validate(self, attrs):
        attrs = super().validate(attrs)
        scope = attrs.get("scope") or (self.instance.scope if self.instance else None)
        if not scope:
            return attrs

        # Collect distinct non-empty limit_period values from limit-based components
        limit_periods = set(
            scope.components.filter(billing_type=BillingTypes.LIMIT)
            .exclude(limit_period__isnull=True)
            .exclude(limit_period="")
            .values_list("limit_period", flat=True)
            .distinct()
        )
        period = period_for_limit_periods(
            limit_periods, attrs.get("period"), creating=self.instance is None
        )
        if period is not None:
            attrs["period"] = period
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        warnings = []
        if instance.applies_to_nobody():
            # Saving such a policy is refused in `validate`, but deleting the
            # last of its organisation groups leaves one behind.
            warnings.append(
                "This policy applies to no organization: it is not applied to "
                "all organizations and names no organization group, so it "
                "neither sends limits to nor evaluates any resource. Apply it "
                "to all organizations or choose organization groups."
            )
        if not utils.offering_has_site_agent_queue(
            instance.scope, ObservableObjectType.RESOURCE_PERIODIC_LIMITS.value
        ):
            warnings += [
                "No site agent has registered a queue for periodic limits updates on "
                "this offering. Periodic settings are delivered over STOMP only, so "
                "the policy cannot be enforced until a queue is registered.",
                "Queues are registered exclusively by a site agent running in "
                "event_process mode — the order_process, membership_sync and report "
                "modes never register one. Check that such an agent is running for "
                "this offering, that the offering has stomp_enabled: true and "
                "backend_settings.periodic_limits.enabled: true in the agent "
                "configuration, and restart the event_process agent after changing "
                "its configuration. Requires site agent 0.8.0 or newer.",
            ]
        if warnings:
            data["warnings"] = warnings
        return data


class SlurmPolicyPreviewRequestSerializer(serializers.Serializer):
    """Serializer for SLURM policy impact preview request."""

    allocation = serializers.FloatField(
        required=False,
        default=1000,
        help_text="Base allocation for the period (in node-hours or billing units)",
    )
    grace_ratio = serializers.FloatField(
        required=False,
        default=0.2,
        min_value=0,
        max_value=1,
        help_text="Grace ratio for overconsumption allowance (0.2 = 20%)",
    )
    previous_usage = serializers.FloatField(
        required=False,
        default=0,
        help_text="Usage from the previous period",
    )
    carryover_factor = serializers.IntegerField(
        required=False,
        default=50,
        min_value=0,
        max_value=100,
        help_text="Maximum percentage of base allocation that can carry over (0-100)",
    )
    carryover_enabled = serializers.BooleanField(
        required=False,
        default=True,
        help_text="Whether unused allocation carries over to next period",
    )
    limit_type = serializers.ChoiceField(
        choices=models.SlurmPeriodicUsagePolicy._meta.get_field("limit_type").choices,
        required=False,
        help_text=(
            "SLURM limit type the command preview uses; 'none' previews no limit "
            "command. Defaults to the limit type of the offering's saved policy, "
            "else GrpTRESMins."
        ),
    )
    resource_uuid = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Optional resource UUID to use for current usage data",
    )
    current_usage = serializers.FloatField(
        required=False,
        default=0,
        help_text="Current usage in this period (manual input or from resource)",
    )
    daily_usage_rate = serializers.FloatField(
        required=False,
        default=0,
        help_text="Average daily usage rate for projections",
    )


class SlurmPolicyThresholdsSerializer(serializers.Serializer):
    """Serializer for QoS threshold values."""

    allocation = serializers.FloatField()
    grace_ratio = serializers.FloatField()
    notification_ratio = serializers.FloatField()
    notification_threshold = serializers.FloatField()
    slowdown_threshold = serializers.FloatField()
    blocked_threshold = serializers.FloatField()


class SlurmPolicyCarryoverSerializer(serializers.Serializer):
    """Serializer for carryover calculation details."""

    previous_usage = serializers.FloatField()
    carryover_factor = serializers.IntegerField()
    base_allocation = serializers.FloatField()
    unused = serializers.FloatField()
    carryover_cap = serializers.FloatField()
    carryover = serializers.FloatField()
    total_allocation = serializers.FloatField()


class SlurmPolicyDateProjectionSerializer(serializers.Serializer):
    """Serializer for a single date projection."""

    days = serializers.IntegerField(allow_null=True)
    date = serializers.DateField(allow_null=True)
    status = serializers.ChoiceField(choices=["never", "exceeded", "projected"])


class SlurmPolicyDateProjectionsSerializer(serializers.Serializer):
    """Serializer for all date projections."""

    notification = SlurmPolicyDateProjectionSerializer()
    slowdown = SlurmPolicyDateProjectionSerializer()
    blocked = SlurmPolicyDateProjectionSerializer()


class SlurmCommandSerializer(serializers.Serializer):
    """Serializer for a SLURM command preview."""

    type = serializers.CharField(
        help_text="Command type: fairshare, limits, qos, reset_usage"
    )
    description = serializers.CharField(help_text="Human-readable description")
    command = serializers.CharField(help_text="Actual shell command")
    parameters = serializers.DictField(help_text="Command parameters")


class SlurmCommandHistorySerializer(serializers.ModelSerializer):
    """Serializer for executed command history."""

    class Meta:
        model = models.SlurmCommandHistory
        fields = [
            "uuid",
            "command_type",
            "description",
            "shell_command",
            "parameters",
            "executed_at",
            "execution_mode",
            "success",
            "error_message",
        ]


class SlurmPolicyPreviewResponseSerializer(serializers.Serializer):
    """Serializer for SLURM policy impact preview response."""

    base_allocation = serializers.FloatField()
    effective_allocation = serializers.FloatField()
    carryover_enabled = serializers.BooleanField()
    carryover = SlurmPolicyCarryoverSerializer(allow_null=True)
    thresholds = SlurmPolicyThresholdsSerializer()
    grace_ratio = serializers.FloatField()
    carryover_factor = serializers.IntegerField()
    # Resource-specific fields (optional)
    current_usage = serializers.FloatField(required=False)
    daily_usage_rate = serializers.FloatField(required=False)
    usage_percentage = serializers.FloatField(required=False)
    current_qos_status = serializers.ChoiceField(
        choices=["normal", "notification", "slowdown", "blocked"],
        required=False,
    )
    date_projections = SlurmPolicyDateProjectionsSerializer(required=False)
    # Command preview and history (new fields)
    preview_commands = SlurmCommandSerializer(many=True, required=False)
    command_history = SlurmCommandHistorySerializer(many=True, required=False)
    billing_period_start = serializers.DateField(required=False)
    billing_period_end = serializers.DateField(required=False)


class SlurmCommandResultSerializer(serializers.Serializer):
    """Serializer for site agent command result report-back."""

    resource_uuid = serializers.UUIDField(
        help_text="UUID of the resource the command was applied to",
    )
    success = serializers.BooleanField(
        help_text="Whether the command was applied successfully",
    )
    error_message = serializers.CharField(
        required=False,
        default="",
        allow_blank=True,
        help_text="Error message if the command failed",
    )
    mode = serializers.ChoiceField(
        choices=["production", "emulator"],
        default="production",
        help_text="Execution mode of the command",
    )
    commands_executed = serializers.ListField(
        child=serializers.CharField(),
        required=False,
        default=list,
        help_text="List of shell commands actually executed by the site agent",
    )


class SlurmPolicyEvaluationLogSerializer(serializers.ModelSerializer):
    """Serializer for SLURM policy evaluation log entries."""

    resource_name = serializers.CharField(source="resource.name", read_only=True)
    resource_uuid = serializers.UUIDField(source="resource.uuid", read_only=True)
    actions_taken = serializers.ListField(child=serializers.CharField(), read_only=True)

    class Meta:
        model = models.SlurmPolicyEvaluationLog
        fields = [
            "uuid",
            "resource_uuid",
            "resource_name",
            "billing_period",
            "usage_percentage",
            "grace_limit_percentage",
            "actions_taken",
            "previous_state",
            "new_state",
            "stomp_message_sent",
            "site_agent_confirmed",
            "site_agent_response",
            "evaluated_at",
        ]


class SlurmPolicyEvaluateRequestSerializer(serializers.Serializer):
    """Request serializer for dry-run and evaluate actions."""

    resource_uuid = serializers.UUIDField(
        required=False,
        allow_null=True,
        help_text="Evaluate a specific resource. If omitted, evaluates all offering resources.",
    )


class SlurmPolicyDryRunResourceSerializer(serializers.Serializer):
    """Serializer for a single resource result in a dry-run."""

    resource_uuid = serializers.UUIDField()
    resource_name = serializers.CharField()
    usage_percentage = serializers.FloatField()
    paused = serializers.BooleanField()
    downscaled = serializers.BooleanField()
    would_trigger = serializers.ListField(child=serializers.CharField())


class SlurmPolicyDryRunResponseSerializer(serializers.Serializer):
    """Response serializer for dry-run action."""

    policy_uuid = serializers.UUIDField()
    billing_period = serializers.CharField()
    grace_limit_percentage = serializers.FloatField()
    resources = SlurmPolicyDryRunResourceSerializer(many=True)


class SlurmPolicyEvaluateResourceSerializer(serializers.Serializer):
    """Serializer for a single resource result in an evaluation."""

    resource_uuid = serializers.UUIDField()
    resource_name = serializers.CharField()
    usage_percentage = serializers.FloatField()
    actions_taken = serializers.ListField(child=serializers.CharField())
    previous_state = serializers.DictField()
    new_state = serializers.DictField()


class SlurmPolicyEvaluateResponseSerializer(serializers.Serializer):
    """Response serializer for evaluate action."""

    policy_uuid = serializers.UUIDField()
    billing_period = serializers.CharField()
    resources = SlurmPolicyEvaluateResourceSerializer(many=True)
