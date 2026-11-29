from waldur_mastermind.chat.ui_registry import ui_registry

ui_registry.register(
    key="markdown",
    name="Markdown Content",
    description="Standard markdown text",
    schema={
        "type": "object",
        "required": ["c"],
        "properties": {"c": "string"},
    },
    # No triggers, handled by parser as default text
)

ui_registry.register(
    key="code",
    name="Code Block",
    description="Syntax highlighted code",
    schema={
        "type": "object",
        "required": ["c", "t"],
        "properties": {"c": "string", "t": "string"},
    },
    lexical_triggers=[""],
    is_default_for_code=True,  # Handles unknown tags like ```foobar
    has_loading_state=True,
)


ui_registry.register(
    key="mermaid",
    name="Mermaid Diagram",
    description="Mermaid diagrams",
    schema={
        "type": "object",
        "required": ["c"],
        "properties": {"c": "string"},
    },
    lexical_triggers=["mermaid"],
    has_loading_state=True,
)


ui_registry.register(
    key="load",
    name="Loading Indicator",
    description="Indicates that a block is currently generating",
    schema={
        "type": "object",
        "required": ["t"],
        "properties": {"t": "string"},
    },
)


ui_registry.register(
    key="vm_order",
    name="VM Order Result",
    description="Structured display of VM creation order result or configuration form",
    schema={
        "type": "object",
        "required": [
            "name",
            "status",
        ],  # order_id not required (preview has no order yet)
        "properties": {
            "order_id": {"type": "string"},  # Order UUID (only in success/error)
            "name": {"type": "string"},  # VM name
            "flavor": {
                "type": "string"
            },  # Flavor display (e.g., "m1.small (2 vCPU, 4GB RAM)")
            "image": {"type": "string"},  # Image name
            "status": {
                "type": "string"
            },  # Order state (offering_form/form/preview/success/error)
            "message": {
                "type": "string",
                "nullable": True,
            },  # Success message (optional)
            "error": {"type": "string"},  # Error message (optional)
            "content": {
                "type": "string"
            },  # Preview intro text or form instructions (optional)
            "project": {"type": "string"},  # Project name (optional)
            "organization": {"type": "string"},  # Organization/customer name (optional)
            "project_uuid": {"type": "string"},  # Project UUID (optional)
            "flavors": {"type": "array"},  # Available flavors list (form mode only)
            "images": {"type": "array"},  # Available images list (form mode only)
            "projects": {
                "type": "array"
            },  # Available projects list (project_form mode only)
            "offerings": {
                "type": "array"
            },  # Available offerings list (offering_form mode only)
            "network": {"type": "string"},  # Network name or "default" (optional)
            "ssh_key_name": {
                "type": "string",
                "nullable": True,
            },  # SSH key name (optional)
            "system_volume_size": {"type": "number"},  # Volume size in GB (optional)
            "preview_id": {"type": "string"},  # Identifies a preview card
            # "nullable": a preview sends every field, null when unset.
            "offering": {"type": "string"},  # Offering ordered from
            "security_groups": {"type": "array"},  # Security group names
            # Cloud-init script: flag, full text, folded start.
            "has_user_data": {"type": "boolean"},
            "user_data": {"type": "string", "nullable": True},
            "user_data_excerpt": {"type": "string", "nullable": True},
            "price": {"type": "string", "nullable": True},  # Plan price per period
            "price_components": {"type": "array"},  # Priced components
            # Preview only: what the client sends back with the user's
            # confirmation (chat/confirmations.py), and until when. The
            # token is in the live frame only, never in Message.blocks.
            "confirmation_token": {"type": "string", "nullable": True},
            "confirmation_expires_at": {"type": "string", "nullable": True},
        },
    },
)


ui_registry.register(
    key="hpc_job",
    name="HPC Job",
    description="Batch job preview, validation errors or submission result from plan_hpc_job/submit_hpc_job",
    schema={
        "type": "object",
        "required": ["name", "status"],
        "properties": {
            "status": {"type": "string"},  # preview / error / submitted
            "name": {"type": "string"},  # job name
            "allocation": {"type": "string"},  # Waldur resource name
            "allocation_uuid": {"type": "string"},
            "account": {"type": "string"},  # Slurm account the job is charged to
            "cluster": {"type": "string"},  # FirecREST system name
            "partition": {"type": "string"},
            "script": {"type": "string"},  # rendered batch script
            "files": {"type": "array"},  # [{name, content}] the script writes
            "errors": {"type": "array"},  # limit violations (status=error)
            "warnings": {"type": "array"},
            "job_id": {"type": "string"},  # status=submitted
        },
    },
)


ui_registry.register(
    key="chart",
    name="Chart",
    description="Data-only chart spec (waldur_core.core.chart_spec) from the HPC insight tools",
    schema={
        "type": "object",
        "required": ["chart_type", "title", "series"],
        "properties": {
            "chart_type": {"type": "string"},
            "title": {"type": "string"},
            "subtitle": {"type": "string"},
            "x": {"type": "object"},
            "y": {"type": "object"},
            "y2": {"type": "object"},
            "series": {"type": "array"},
            "annotations": {"type": "array"},
            "link": {"type": "object"},
            "empty_message": {"type": "string"},
        },
    },
)


ui_registry.register(
    key="resource_list",
    name="Resource List",
    description="Signals the frontend to render a paginated resource table via the marketplace API",
    schema={
        "type": "object",
        "required": [],
        "properties": {
            "project_uuid": {"type": "string"},
            "customer_uuid": {"type": "string"},
            "category_uuid": {"type": "string"},
            "state": {"type": "array"},
        },
    },
    has_loading_state=True,
)


ui_registry.register(
    key="homeport_nav",
    name="HomePort Navigation",
    description="Navigation links and action buttons for navigating to HomePort pages",
    schema={
        "type": "object",
        "required": ["links"],
        "properties": {
            "links": {
                "type": "array",
            },  # [{label, url, variant (primary/secondary/info), icon?}]
            "content": {
                "type": "string",
            },  # Brief caption text shown above links
        },
    },
)


# Interactive question form emitted by the ``ask_user`` meta-tool. Top-level
# schema is intentionally loose — deep per-question validation is the tool's
# job. The frontend picks the rendering mode per question based on the
# `options` count: 2–4 → button group, 5–20 → searchable list, absent →
# free-form text input. ``has_loading_state=False`` because the tool is a
# synchronous shape validator with no DB work.
ui_registry.register(
    key="ask_user_form",
    name="Ask User Form",
    description=(
        "Interactive multi-question form. Each question has an optional "
        "header, a question text, and either a 2–20-option choice set or a "
        "free-form text input. The user's selections are composed into a "
        "natural-language follow-up message."
    ),
    schema={
        "type": "object",
        "required": ["questions"],
        "properties": {
            "questions": {"type": "array"},
            "context": {"type": "string"},
        },
    },
    has_loading_state=False,
)
