from django.apps import AppConfig


def _sets_backend_limits(offering) -> bool:
    # A SLURM periodic usage policy computes the backend limit from
    # resource.limits with its grace ratio applied.
    from waldur_mastermind.policy import models

    return models.SlurmPeriodicUsagePolicy.objects.filter(scope=offering).exists()


def _validate_resource_cost(resource, cost) -> None:
    from waldur_mastermind.policy import handlers

    handlers.validate_resource_creation_against_cost_policies(
        resource=resource, cost=cost
    )


def _check_new_resource(resource) -> None:
    from waldur_mastermind.policy import handlers

    handlers.check_new_resource_against_usage_policies(resource)


def _check_template_policy(section, components):
    from waldur_mastermind.policy import template_policy

    return template_policy.check_template_policy(section, components)


def _may_see_template_policy(request, offering):
    from waldur_mastermind.policy import template_policy

    return template_policy.may_see_template_policy(request, offering)


def _template_policy(offering):
    from waldur_mastermind.policy import template_policy

    return template_policy.template_policy(offering)


def _create_template_policy(offering, section, user, request):
    from waldur_mastermind.policy import template_policy

    return template_policy.create_template_policy(offering, section, user, request)


def _put_template_policy(offering, section, user):
    from waldur_mastermind.policy import template_policy

    return template_policy.put_template_policy(offering, section, user)


def _snapshot_estimated_cost_policies(resource):
    from waldur_mastermind.policy import rebill_helpers

    return rebill_helpers.snapshot_estimated_cost_policies(resource)


def _get_policy_scope_label(policy) -> str:
    from waldur_mastermind.policy import rebill_helpers

    return rebill_helpers.get_policy_scope_label(policy)


def _preview_policy_action_resources(policy, action_name, meta, now_triggered):
    from waldur_mastermind.policy import rebill_helpers

    return rebill_helpers.preview_policy_action_resources(
        policy, action_name, meta, now_triggered
    )


class PolicyConfig(AppConfig):
    name = "waldur_mastermind.policy"
    verbose_name = "Policy"

    def ready(self):
        from django.db.models import signals

        from waldur_core.core import contributions
        from waldur_core.core import events as domain_events
        from waldur_core.core.utils import camel_case_to_underscore
        from waldur_core.logging import context_rules
        from waldur_core.logging import utils as logging_utils
        from waldur_core.structure import models as structure_models
        from waldur_mastermind.invoices import models as invoices_models
        from waldur_mastermind.invoices import serializers as invoices_serializers
        from waldur_mastermind.marketplace.resources import utils as resources_utils
        from waldur_mastermind.marketplace.usage import models as usage_models
        from waldur_mastermind.policy import figures, handlers, policy_actions
        from waldur_mastermind.policy import serializers as policy_serializers

        from . import models

        context_rules.register_context_rule(figures.withhold_policy_figures)
        # The organization's feed has no such rows, and those who read it are
        # told the project's costs.
        logging_utils.register_scope_event_filter(
            structure_models.Project, figures.project_event_rows, wider_feeds=True
        )

        for klass in [
            models.ProjectEstimatedCostPolicy,
            models.CustomerEstimatedCostPolicy,
            models.OfferingEstimatedCostPolicy,
            models.OfferingUsagePolicy,
            models.SlurmPeriodicUsagePolicy,  # Add SLURM periodic policy to signal handling
            models.CustomerComponentUsagePolicy,
        ]:
            klass_name = camel_case_to_underscore(klass.__name__)

            if klass.trigger_class:
                # Handlers whose trigger_class is ComponentUsage are invoked
                # from process_component_usage_billing instead of from the
                # request thread, so they're not wired as direct post_save
                # listeners.
                if klass.trigger_class is usage_models.ComponentUsage:
                    continue
                signals.post_save.connect(
                    getattr(handlers, f"{klass_name}_trigger_handler"),
                    sender=klass.trigger_class,
                    dispatch_uid=f"{klass_name}_handler",
                )

            for observable_klass in klass.observable_classes:
                signals.post_save.connect(
                    handlers.get_estimated_cost_policy_handler_for_observable_class(
                        klass, observable_klass
                    ),
                    sender=observable_klass,
                    dispatch_uid=f"{klass_name}_handler_for_observable_class",
                    weak=False,  # Handler is a closure, needs strong reference
                )

        signals.post_save.connect(
            handlers.customer_credit_changed_handler,
            sender=invoices_models.CustomerCredit,
            dispatch_uid="customer_credit_changed_handler",
        )

        signals.post_save.connect(
            handlers.project_credit_changed_handler,
            sender=invoices_models.ProjectCredit,
            dispatch_uid="project_credit_changed_handler",
        )

        signals.m2m_changed.connect(
            handlers.customer_credit_offerings_list_changed_handler,
            sender=invoices_models.CustomerCredit.offerings.through,
            dispatch_uid="customer_credit_offerings_list_changed_handler",
        )

        # Every policy class whose actions can pause, downscale or restrict
        # gets its resets run when it is deleted. Offering policies are left
        # out: their actions have no reset. SLURM periodic usage policies lift
        # their flags in lift_slurm_actions_upon_policy_deletion below.
        # After the delete, not before: Django sends every pre_delete of a
        # bulk delete before it removes any row, so each policy would still
        # find the others it is deleted with, and keep their flags on.
        for policy_class in (
            models.ProjectEstimatedCostPolicy,
            models.CustomerEstimatedCostPolicy,
            models.CustomerComponentUsagePolicy,
        ):
            signals.post_delete.connect(
                handlers.run_reset_actions_upon_cost_policy_deletion,
                sender=policy_class,
                dispatch_uid=(
                    "waldur_mastermind.policy.run_reset_actions_upon_cost_policy_deletion"
                    f"_{policy_class.__name__}"
                ),
            )

        if policy_actions.policies_keep_paused not in resources_utils.PAUSE_KEEPERS:
            resources_utils.PAUSE_KEEPERS.append(policy_actions.policies_keep_paused)
        if (
            policy_actions.policies_keep_downscaled
            not in resources_utils.DOWNSCALE_KEEPERS
        ):
            resources_utils.DOWNSCALE_KEEPERS.append(
                policy_actions.policies_keep_downscaled
            )

        signals.m2m_changed.connect(
            handlers.release_slurm_flags_upon_customer_groups_change,
            sender=structure_models.Customer.organization_groups.through,
            dispatch_uid="waldur_mastermind.policy.release_slurm_flags_upon_customer_groups_change",
        )

        signals.pre_delete.connect(
            handlers.release_slurm_flags_upon_organization_group_deletion,
            sender=structure_models.OrganizationGroup,
            dispatch_uid="waldur_mastermind.policy.release_slurm_flags_upon_organization_group_deletion",
        )

        signals.post_delete.connect(
            handlers.lift_slurm_actions_upon_policy_deletion,
            sender=models.SlurmPeriodicUsagePolicy,
            dispatch_uid="waldur_mastermind.policy.lift_slurm_actions_upon_policy_deletion",
        )

        from waldur_mastermind.invoices import events as invoices_events
        from waldur_mastermind.invoices import hooks as invoices_hooks
        from waldur_mastermind.marketplace import hooks as marketplace_hooks
        from waldur_mastermind.marketplace.orders import events as orders_events

        domain_events.subscribe_on_commit(
            invoices_events.ComponentUsageBilled,
            handlers.evaluate_usage_policies_when_usage_billed,
            dispatch_uid="waldur_mastermind.policy.evaluate_usage_policies_when_usage_billed",
        )
        domain_events.subscribe_on_commit(
            orders_events.ResourceLimitsApplied,
            handlers.reevaluate_slurm_policies_when_limits_updated,
            dispatch_uid="waldur_mastermind.policy.reevaluate_slurm_policies_when_limits_updated",
        )

        marketplace_hooks.policy.register(
            marketplace_hooks.PolicyProvider(
                sets_backend_limits=_sets_backend_limits,
                validate_resource_cost=_validate_resource_cost,
                check_new_resource=_check_new_resource,
                check_template_policy=_check_template_policy,
                template_policy=_template_policy,
                may_see_template_policy=_may_see_template_policy,
                create_template_policy=_create_template_policy,
                put_template_policy=_put_template_policy,
            )
        )
        invoices_hooks.policy.register(
            invoices_hooks.PolicyProvider(
                snapshot_estimated_cost_policies=_snapshot_estimated_cost_policies,
                get_policy_scope_label=_get_policy_scope_label,
                preview_policy_action_resources=_preview_policy_action_resources,
            )
        )
        contributions.register(
            policy_serializers.ProjectEstimatedCostPolicySerializer,
            invoices_serializers.PROJECT_POLICY_PROJECT_CREDIT,
            invoices_serializers.PROJECT_POLICY_CUSTOMER_CREDIT,
        )
        contributions.register(
            policy_serializers.CustomerEstimatedCostPolicySerializer,
            invoices_serializers.CUSTOMER_POLICY_CREDIT,
        )
