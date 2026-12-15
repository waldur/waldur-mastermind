"""Shared plumbing for the HPC tools: allocation lookup and error shaping.

The tools are a thin layer over ``waldur_firecrest.workspace.HpcWorkspace``,
the same service the HPC workspace REST API uses, so the assistant can never
do more than the user could do in the UI: FirecREST runs everything as the
user, and the workspace confines jobs to the allocation's Slurm account.
"""

from waldur_firecrest.client import FirecrestException
from waldur_firecrest.monitoring import MonitorException
from waldur_firecrest.options import FirecrestPluginOptions
from waldur_firecrest.workspace import (
    HpcWorkspace,
    WorkspaceUnavailable,
    is_firecrest_enabled,
    resources_for_user,
)
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    consumer_resources,
    validate_uuid,
)

ALLOCATION_PROPERTY = {
    "allocation": {
        "type": "string",
        "description": (
            "HPC allocation: its UUID from list_hpc_allocations, or its name. "
            "May be omitted when the user has exactly one allocation."
        ),
    }
}


class AllocationNotResolved(Exception):
    def __init__(self, result: dict):
        super().__init__(result.get("summary", ""))
        self.result = result


def allocation_summary(resource) -> dict:
    options = FirecrestPluginOptions.of(resource.offering)
    return {
        "uuid": resource.uuid.hex,
        "name": resource.name,
        "account": resource.backend_id,
        "cluster": options.firecrest_system_name
        or options.slurm_monitor_cluster_name
        or "",
        # Without FirecREST, jobs can be followed but not submitted or cancelled.
        "can_run_jobs": is_firecrest_enabled(resource.offering),
        "offering": resource.offering.name,
        "project": resource.project.name,
        "organization": resource.project.customer.name,
    }


def visible_allocations(access: AccessContext):
    """The allocations the caller sees in the consumer resource list.

    resources_for_user applies the roles alone, not the network rules the list
    adds from the request.
    """
    return resources_for_user(access.user).filter(
        pk__in=consumer_resources(access).values("pk")
    )


def resolve_workspace(access: AccessContext, arguments: dict) -> HpcWorkspace:
    """Find the allocation the user means, or raise with a result to return."""
    resources = visible_allocations(access)
    reference = (arguments.get("allocation") or "").strip()
    if reference:
        if validate_uuid(reference):
            matches = list(resources.filter(uuid=reference))
        else:
            matches = list(resources.filter(name__iexact=reference)) or list(
                resources.filter(name__icontains=reference)
            )
    else:
        matches = list(resources[:16])

    if not matches:
        summary = (
            f"No HPC allocation matches '{reference}'."
            if reference
            else "You have no HPC allocations connected to FirecREST or a cluster monitor."
        )
        raise AllocationNotResolved({"type": "error", "summary": summary})
    if len(matches) > 1:
        raise AllocationNotResolved(
            {
                "type": "validation_error",
                "summary": "Several HPC allocations match; ask the user which one "
                "and pass its uuid as `allocation`.",
                "data": {"allocations": [allocation_summary(r) for r in matches]},
            }
        )
    try:
        return HpcWorkspace.for_resource(matches[0], access.user)
    except WorkspaceUnavailable as e:
        raise AllocationNotResolved({"type": "error", "summary": str(e)})


def run(access: AccessContext, arguments: dict, action) -> dict:
    """Resolve the workspace and run *action(workspace)*, mapping failures."""
    try:
        workspace = resolve_workspace(access, arguments)
        return action(workspace)
    except AllocationNotResolved as e:
        return e.result
    except WorkspaceUnavailable as e:
        return {"type": "error", "summary": str(e)}
    except FirecrestException as e:
        return {"type": "error", "summary": str(e)}
    except MonitorException as e:
        # Jobs come from the cluster monitor when there is no FirecREST.
        return {"type": "error", "summary": str(e)}


def job_summary(job: dict) -> dict:
    status = job.get("status") or {}
    time = job.get("time") or {}
    job_id = job.get("jobId")
    return {
        # FirecREST lists ids as numbers, and the model copies them into
        # job_id, which takes a string.
        "job_id": None if job_id is None else str(job_id),
        "name": job.get("name"),
        "state": status.get("state"),
        "state_reason": status.get("stateReason"),
        "exit_code": status.get("exitCode"),
        "partition": job.get("partition"),
        "nodes": job.get("nodes"),
        "elapsed_seconds": time.get("elapsed"),
        # FirecREST reports the limit in seconds.
        "time_limit_minutes": time["limit"] // 60 if time.get("limit") else None,
        "working_directory": job.get("workingDirectory"),
        **{
            key: value
            for key, value in (job.get("metrics") or {}).items()
            if value is not None
        },
    }


JOB_SPEC_PROPERTIES = {
    "name": {
        "type": "string",
        "description": "Job name: letters, digits, '.', '_' or '-'.",
    },
    "commands": {
        "type": "string",
        "description": "Shell commands the job runs, e.g. 'srun gmx mdrun -s topol.tpr'. "
        "Do not include #SBATCH lines or module loads; use the other fields.",
    },
    "partition": {"type": "string", "description": "Partition name."},
    "qos": {"type": "string", "description": "QoS name, if not the default."},
    "nodes": {"type": "integer", "minimum": 1},
    "ntasks_per_node": {"type": "integer", "minimum": 1},
    "cpus_per_task": {"type": "integer", "minimum": 1},
    "memory_mb": {"type": "integer", "minimum": 1, "description": "Memory per node."},
    "time_limit_minutes": {
        "type": "integer",
        "minimum": 1,
        "description": "Wall-time limit in minutes, not seconds: 10 for ten "
        "minutes, 240 for four hours.",
    },
    "gpus_per_node": {"type": "integer", "minimum": 0},
    "modules": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Setup lines exactly as find_hpc_software returned them "
        "('setup' lines first, then 'load' lines).",
    },
    "working_directory": {
        "type": "string",
        "description": "Absolute path; defaults to the user's home directory.",
    },
    "files": {
        "type": "array",
        "maxItems": 16,
        "description": "Files the job writes into its working directory before "
        "the commands run. Put a program the job runs here, e.g. "
        "{'name': 'matmul.py', 'content': '<the program>'} with the commands "
        "'python3 matmul.py', rather than writing it out in the commands.",
        "items": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Plain file name: no directories, not starting "
                    "with '.'.",
                },
                "content": {"type": "string", "maxLength": 64 * 1024},
            },
            "required": ["name", "content"],
        },
    },
}
