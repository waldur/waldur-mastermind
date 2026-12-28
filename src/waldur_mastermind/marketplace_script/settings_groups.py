"""Runtime settings of script offerings. Imported while Django settings load: no models here."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_mastermind.marketplace_script.enums import DeploymentOptions

SCRIPT_RUN_MODE_CHOICES = DeploymentOptions.choices


@dataclass(frozen=True)
class ScriptSettings(
    SettingsGroup,
    slug="scripts",
    fieldset="Custom Scripts",
    prefix="",
):
    """How scripts of offerings run: by Docker, by Kubernetes or by an agent."""

    script_run_mode: str = setting(
        default=DeploymentOptions.DOCKER.value,
        choices=SCRIPT_RUN_MODE_CHOICES,
        help_text='Type of jobs deployment. Valid values: "docker" for simple docker deployment, "k8s" for Kubernetes-based one',
    )
    script_pull_min_interval: int = setting(
        default=5 * 60,
        help_text="Seconds a user must wait after requesting a pull of a script offering's resource before requesting another one. 0 turns the limit off.",
    )
    docker_client: Mapping[str, Any] = setting(
        default={"base_url": "unix:///var/run/docker.sock"},
        help_text="Options for docker client. See also: <https://docker-py.readthedocs.io/en/stable/client.html#docker.client.DockerClient>",
    )
    docker_run_options: Mapping[str, Any] = setting(
        default={"mem_limit": "512m"},
        help_text="Options for the script containers, passed to docker-py's containers.create: <https://docker-py.readthedocs.io/en/stable/containers.html#docker.models.containers.ContainerCollection.create>. remove, detach, stdout, stderr, stream and auto_remove are ignored. read_only is not supported: the script is copied into the container before it starts.",
    )
    docker_remove_container: bool = setting(
        default=True,
        help_text="Remove Docker container after script execution",
    )
    docker_images: Mapping[str, Any] = setting(
        default={
            "python": {"image": "python:3.12-alpine", "command": "python"},
            "shell": {"image": "alpine:3", "command": "sh"},
            "ansible": {
                "image": "alpine/ansible:2.18.6",
                "command": "ansible-playbook",
            },
        },
        help_text="Key is command to execute script, value is a dictionary of image name and command.",
    )
    k8s_namespace: str = setting(
        default="default",
        help_text="Kubernetes namespace where jobs will be executed",
    )
    k8s_config_path: str = setting(
        default="~/.kube/config",
        help_text="Path to Kubernetes configuration file",
    )
    k8s_job_timeout: int = setting(
        default=30 * 60,
        help_text="Timeout for execution of one Kubernetes job in seconds",
    )
    k8s_job_ephemeral_storage_limit: str = setting(
        default="1Gi",
        help_text="Local disk a script Job may use: its writable layer, logs and scratch "
        "files, as a Kubernetes quantity such as 1Gi. The kubelet evicts a pod "
        "that exceeds it, and the order fails. Empty means no limit.",
    )
