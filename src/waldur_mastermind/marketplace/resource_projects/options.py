from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions

ResourceProjectsLimitPolicy = Literal["none", "per_project", "aggregate"]


@dataclass(frozen=True)
class ResourceProjectsPluginOptions(PluginOptions):
    enable_resource_projects: bool = option(
        default=False,
        help_text="Enable sub-project management within resources.",
    )
    resource_projects_limit_policy: ResourceProjectsLimitPolicy | None = option(
        allow_blank=True,
        allow_null=True,
        help_text="How parent resource limits are enforced on child resource "
        "projects: 'none' (accepted as-is, default), 'per_project' (each resource "
        "project limit must be within the parent resource limit), or 'aggregate' "
        "(the sum of all resource project limits must be within the parent limit).",
    )
    auto_ok_resource_projects: bool = option(
        default=False,
        help_text=(
            "If set to True, newly-created resource projects are immediately "
            "transitioned from CREATING to OK on save, bypassing the "
            "provider/site-agent reconciliation callback. Use for offerings "
            "that have no external backend to reconcile against."
        ),
    )
    resource_projects_limits_required: bool = option(
        default=False,
        help_text=(
            "If set to True, every limit-billing component declared by the "
            "offering must have a value when creating or updating a "
            "resource project. Use this for backends that reject projects "
            "without resource quotas (e.g. the rancher-keycloak-operator's "
            "project-level resourceQuota.limit cap)."
        ),
    )
    create_orders_on_resource_project_change: bool = option(
        default=False,
        help_text="If set to True, create orders when resource projects are created, updated or deleted.",
    )
