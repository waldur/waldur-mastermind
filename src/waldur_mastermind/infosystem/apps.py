from django.apps import AppConfig
from django.db.models import signals


class InfosystemConfig(AppConfig):
    name = "waldur_mastermind.infosystem"
    verbose_name = "Infosystems"

    def ready(self):
        from waldur_core.core import events as domain_events
        from waldur_core.logging import utils as logging_utils
        from waldur_core.permissions.utils import (
            register_role_change_guard,
            register_role_event_describer,
        )
        from waldur_core.structure import models as structure_models
        from waldur_core.structure import signals as structure_signals
        from waldur_mastermind.marketplace import dependents as marketplace_dependents

        from . import dependents, filters, handlers, models, pat_templates

        marketplace_dependents.register_provider(dependents.provider)
        # Whoever sees an infosystem reads its event feed, except the
        # bindings and dependencies a project-level user may not see. Its
        # events still reach the organization's feed, which only the
        # organization's owners read.
        logging_utils.register_scope_event_filter(
            models.InfosystemEnvironment, filters.event_rows, wider_feeds=True
        )
        pat_templates.register_templates()
        register_role_event_describer(
            models.InfosystemEnvironment, handlers.describe_environment_role_event
        )
        register_role_change_guard(handlers.guard_environment_role_escalation)
        signals.pre_delete.connect(
            handlers.revoke_roles_on_environment_deletion,
            sender=models.InfosystemEnvironment,
            dispatch_uid="waldur_mastermind.infosystem.revoke_roles_on_infosystem_deletion",
        )

        # A deleted resource leaves its live bindings to the periodic
        # re-evaluation, which ends them; until then nothing counts them.
        domain_events.subscribe_on_commit(
            handlers.BINDING_EVENTS,
            handlers.update_bindings_on_resource_change,
            dispatch_uid="waldur_mastermind.infosystem.update_bindings_on_resource_change",
        )
        # A security-group change can add or remove a dependency between
        # components; re-detect the environments of the tenant (#1635).
        from waldur_openstack import models as openstack_models

        for signal, uid in (
            (signals.post_save, "save"),
            (signals.post_delete, "delete"),
        ):
            signal.connect(
                handlers.redetect_on_rule_change,
                sender=openstack_models.SecurityGroupRule,
                dispatch_uid=f"waldur_mastermind.infosystem.redetect_on_rule_{uid}",
            )
        signals.post_delete.connect(
            handlers.redetect_on_group_deletion,
            sender=openstack_models.SecurityGroup,
            dispatch_uid="waldur_mastermind.infosystem.redetect_on_group_deletion",
        )
        for model in (openstack_models.Instance, openstack_models.Port):
            signals.m2m_changed.connect(
                handlers.redetect_on_held_groups_change,
                sender=model.security_groups.through,
                dispatch_uid=f"waldur_mastermind.infosystem.redetect_on_{model.__name__}_groups",
            )
        structure_signals.project_moved.connect(
            handlers.retire_environments_of_moved_project,
            sender=structure_models.Project,
            dispatch_uid="waldur_mastermind.infosystem.retire_infosystems_of_moved_project",
        )
