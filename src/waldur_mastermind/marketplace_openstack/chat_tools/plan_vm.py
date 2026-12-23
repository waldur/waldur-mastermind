"""Iterative VM-creation orchestrator.

Each call inspects what's resolved and returns either an `ask_user_form`
for the next missing field or a `vm_order` preview when everything is
resolved. A preview stores the complete order as a pending confirmation
(chat/confirmations.py) and carries its token for the client: the order is
placed by `create_vm` only when the user confirms that preview. `plan_vm`
itself never orders anything.

State machine:
    no project                                  → needs_project
    project, >1 valid offering                  → needs_offering
    project, 1 valid offering                   → auto-resolves
    project + offering, flavor/image missing    → needs_config (1–2 Qs)
    project + offering + flavor + image, no name → needs_name
    all resolved + valid                         → ready (vm_order preview)
"""

import uuid
from typing import cast

from django.core.exceptions import PermissionDenied
from rest_framework.exceptions import ValidationError as DRFValidationError

from waldur_mastermind.chat import confirmations
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.base import BaseTool, ToolDefinition
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import prices_shown
from waldur_mastermind.marketplace_openstack.chat_tools.helpers import (
    MultipleOfferingsAvailable,
    build_order_attributes,
    format_needs_config,
    format_needs_name,
    format_needs_offering,
    format_needs_project,
    format_vm_error,
    format_vm_preview,
    get_offering,
    get_plan,
    get_project,
    list_compatible_projects,
    planned_order,
    preview_fields,
    resolve_flavor,
    resolve_image,
    resolve_security_groups,
    resolve_ssh_key,
    resolve_subnet,
    validate_flavor_image,
)
from waldur_openstack.models import Flavor, Image, Tenant


class PlanVMTool(BaseTool):
    """Iteratively gather VM-creation parameters from the user."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.PLAN_VM,
            category=ToolCategory.VM,
            description=(
                "Iteratively gather VM-creation parameters from the user. "
                "Call with whatever fields you have; returns an "
                "ask_user_form for the next missing field, or a vm_order "
                "preview when everything is resolved. The user confirms the "
                "preview with its Create button, which places the order."
            ),
            usage_instructions=(
                "Iterative VM-creation funnel. Pass every field you already "
                "have — plan_vm reports only what's still missing. Re-call "
                "with the user's reply merged in until the response is a "
                "vm_order preview. Then stop: the user places the order with "
                "the preview's Create button. You cannot create the VM "
                "yourself, and a 'yes' typed in the chat does not create it "
                "either; point the user to the Create button.\n"
                "\n"
                "Always emit a one-sentence lead-in before calling that "
                "frames the next form (e.g. 'Let's set up your VM. First, "
                "pick a project:' on first call; 'Here's the preview. Click "
                "Create when ready.' once the preview returns). The form "
                "ships only the questions; the lead-in is the only framing "
                "the user sees. Don't restate resolved fields as bullets — "
                "the form already reflects them.\n"
                "\n"
                "Never re-call plan_vm twice with the same arguments.\n"
                "\n"
                "`project_uuid`/`offering_uuid` for fresh IDs from this "
                "turn's reply; `*_name` for earlier-turn or user-typed values."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "project_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "Fresh project UUID from a recent plan_vm reply."
                        ),
                    },
                    "project_name": {
                        "type": "string",
                        "description": (
                            "Exact project name (case-insensitive) when "
                            "the UUID isn't fresh."
                        ),
                    },
                    "offering_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Fresh offering UUID from a recent plan_vm reply.",
                    },
                    "flavor": {
                        "type": "string",
                        "description": (
                            "Flavor name resolvable against the tenant "
                            "(e.g. 'small', 'm1.medium')."
                        ),
                    },
                    "image": {
                        "type": "string",
                        "description": (
                            "Image name resolvable against the tenant "
                            "(e.g. 'Ubuntu 22.04')."
                        ),
                    },
                    "name": {
                        "type": "string",
                        "description": "VM name (1–150 characters).",
                    },
                    "network_uuid": {"type": "string"},
                    "ssh_key_name": {"type": "string"},
                    "security_groups": {
                        "type": "array",
                        "items": {"type": "string"},
                    },
                    "system_volume_size": {"type": "integer"},
                    "user_data": {
                        "type": "string",
                        "description": "Cloud-init user data. Stored and transmitted in plain text, "
                        "so it must not contain unencrypted secrets.",
                    },
                },
                "required": [],
            },
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        user = access.user
        project_uuid = (arguments.get("project_uuid") or "").strip()
        project_name = (arguments.get("project_name") or "").strip()

        if not project_uuid and not project_name:
            return format_needs_project(list_compatible_projects(access))

        try:
            project = get_project(
                access, project_uuid=project_uuid, project_name=project_name
            )
        except (ValueError, DRFValidationError, PermissionDenied) as e:
            return format_vm_error(str(e))

        offering_uuid = (arguments.get("offering_uuid") or "").strip()
        try:
            offering = get_offering(user, project, offering_uuid=offering_uuid or None)
        except MultipleOfferingsAvailable as e:
            offerings = [{"uuid": str(o.uuid), "name": o.name} for o in e.offerings]
            return format_needs_offering(offerings)
        except (ValueError, DRFValidationError) as e:
            return format_vm_error(str(e))

        # The scope of an instance offering is the tenant.
        tenant = cast(Tenant, offering.scope)

        flavor_query = (arguments.get("flavor") or "").strip()
        image_query = (arguments.get("image") or "").strip()
        flavor = image = None

        if flavor_query:
            try:
                flavor = resolve_flavor(tenant, flavor_query)
            except ValueError:
                flavor = None
        if image_query:
            try:
                image = resolve_image(tenant, image_query)
            except ValueError:
                image = None

        missing: list[str] = []
        if not flavor:
            missing.append("flavor")
        if not image:
            missing.append("image")

        if not flavor or not image:
            flavors = [
                {"name": f.name, "cores": f.cores, "ram": f.ram}
                for f in Flavor.objects.filter(tenants=tenant).order_by("cores", "ram")
            ]
            images = [
                {"name": i.name}
                for i in Image.objects.filter(tenants=tenant).order_by("name")
            ]
            return format_needs_config(
                flavors=flavors, images=images, missing=tuple(missing)
            )

        name = (arguments.get("name") or "").strip()
        if not name:
            return format_needs_name()

        try:
            validate_flavor_image(flavor, image, arguments)
            # The whole order, so that the preview is what gets ordered.
            subnet = resolve_subnet(tenant, arguments.get("network_uuid"))
            ssh_key = resolve_ssh_key(user, arguments.get("ssh_key_name"))
            security_groups = resolve_security_groups(
                tenant, arguments.get("security_groups", [])
            )
            attributes = build_order_attributes(
                {**arguments, "name": name},
                flavor,
                image,
                subnet,
                ssh_key,
                security_groups,
            )
        except ValueError as e:
            return format_vm_error(str(e))

        plan = get_plan(offering)
        fields = preview_fields(
            project,
            offering,
            plan,
            flavor,
            image,
            subnet,
            ssh_key,
            security_groups,
            attributes,
            show_prices=prices_shown(),
        )
        if access.thread is None:
            # Outside a chat thread (the tool execute endpoint) a preview
            # can't be confirmed, so it gets no token and uses up none.
            return format_vm_preview(fields, preview_id=uuid.uuid4().hex)
        planned = planned_order(project, offering, plan, attributes, fields)
        token, pending = confirmations.issue(
            user,
            ToolName.CREATE_VM,
            planned,
            thread=access.thread,
            turn=access.turn,
        )
        return format_vm_preview(
            fields, pending.uuid.hex, token, expires_at=pending.expires_at
        )


tool_registry.register(PlanVMTool())
