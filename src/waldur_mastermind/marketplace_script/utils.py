import io
import json
import logging
import os
import tarfile
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from docker.errors import ContainerError, DockerException, ImageNotFound
from rest_framework import serializers as rf_serializers

import docker
from waldur_kubernetes import backend as kubernetes_backend
from waldur_kubernetes.exceptions import KubernetesException
from waldur_mastermind.marketplace_script.settings_groups import ScriptSettings

from . import serializers
from .enums import DeploymentOptions
from .exceptions import JobFailedException
from .options import ScriptSecretOptions

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders.models import Order

logger = logging.getLogger(__name__)

# The kubernetes client SDK is imported lazily inside the functions that use it
# (construct_k8s_job_spec / ContainerExecutorMixin.send_request), so it does not
# load at Django startup for deployments that never run scripts on Kubernetes.
# See CLAUDE.md, "Lazy imports for heavy optional backends".


WALDUR_K8S_LABELS = {
    "app.kubernetes.io/managed-by": "waldur",
    "app.kubernetes.io/component": "marketplace-script",
}


def check_docker_socket_access(docker_config):
    base_url = docker_config.get("base_url")

    # Check if base_url is using Unix socket
    if base_url and base_url.startswith("unix://"):
        # Extract socket path from the URL
        socket_path = base_url.replace("unix://", "")

        # Check if socket exists
        if not os.path.exists(socket_path):
            raise FileNotFoundError(f"Docker socket {socket_path} does not exist")

        # Check read and write permissions for current user
        if not os.access(socket_path, os.R_OK | os.W_OK):
            raise PermissionError(
                f"Current user doesn't have read/write permissions for Docker socket at {socket_path}"
            )


def _script_archive(src: str) -> bytes:
    """A tar archive holding ``src`` as /work/script, read-only."""
    data = src.encode("utf-8")
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        work = tarfile.TarInfo("work")
        work.type = tarfile.DIRTYPE
        work.mode = 0o755
        archive.addfile(work)
        script = tarfile.TarInfo("work/script")
        script.size = len(data)
        script.mode = 0o444
        archive.addfile(script, io.BytesIO(data))
    return buffer.getvalue()


# Options containers.run takes for itself rather than passing to create.
# Script containers are created, started, read and removed by Waldur, so these
# do not apply; auto_remove would remove the container before its output is read.
RUN_ONLY_OPTIONS = ("remove", "detach", "stdout", "stderr", "stream", "auto_remove")


def execute_script_in_docker(image, command, src, **kwargs):
    """Run ``src`` in a new container of ``image`` and return its output.

    The script is copied into the container before it starts, so each run
    sees only its own script. A volume shared by all runs, as used before,
    let one service provider's script read the scripts of every run taking
    place at the same time, with any credentials written into them.
    """
    script_settings = ScriptSettings.load()
    check_docker_socket_access(script_settings.docker_client)
    client = docker.DockerClient(**script_settings.docker_client)
    options = dict(script_settings.docker_run_options)
    dropped = [key for key in RUN_ONLY_OPTIONS if options.pop(key, None) is not None]
    if dropped:
        logger.warning(
            "DOCKER_RUN_OPTIONS keys %s apply to containers.run only and are "
            "ignored: script containers are created, started and removed by Waldur.",
            ", ".join(dropped),
        )
    create_kwargs: dict[str, Any] = {
        "image": image,
        "command": [command, "script"],
        "working_dir": "/work",
        **options,
        **kwargs,
    }
    try:
        container = client.containers.create(**create_kwargs)
    except ImageNotFound:
        # containers.run pulls a missing image; create does not.
        client.images.pull(image, platform=options.get("platform"))
        container = client.containers.create(**create_kwargs)
    try:
        container.put_archive("/", _script_archive(src))
        container.start()
        exit_status = container.wait()["StatusCode"]
        if exit_status != 0:
            raise ContainerError(
                container,
                exit_status,
                create_kwargs["command"],
                image,
                # docker-py passes bytes for stderr at runtime; types-docker stubs type it as str | None.
                container.logs(stdout=False, stderr=True),  # ty: ignore[invalid-argument-type]
            )
        return str(container.logs(stdout=True, stderr=True), "utf-8")
    finally:
        if script_settings.docker_remove_container:
            try:
                container.remove(force=True)
            except DockerException:
                # Must not hide the outcome of the run itself.
                logger.warning(
                    "Unable to remove script container %s", container.id, exc_info=True
                )


def construct_k8s_job_spec(image, command, volume_name, config_map_name, environment):
    import kubernetes as k8s

    script_volume = k8s.client.V1Volume(
        name=volume_name,
        config_map=k8s.client.V1ConfigMapVolumeSource(
            name=config_map_name,
            default_mode=0o0444,
        ),
    )
    env = [
        k8s.client.V1EnvVar(name=key, value=value) for key, value in environment.items()
    ]

    script_volume_mount = k8s.client.V1VolumeMount(
        name=volume_name, mount_path="/work/script", sub_path="script"
    )
    # Service providers run code of their choosing here. Requests and limits
    # sit on the container: pod-level resources are a recent field that
    # clusters older than its introduction drop. runAsNonRoot is not set,
    # since the built-in images run as root and the ansible one needs a
    # writable home.
    limits = {"cpu": "500m", "memory": "512Mi"}
    # Without a limit a script can fill the node's disk with files or logs.
    # Kubernetes takes the request to be the limit when only the limit is set.
    script_settings = ScriptSettings.load()
    if script_settings.k8s_job_ephemeral_storage_limit:
        limits["ephemeral-storage"] = script_settings.k8s_job_ephemeral_storage_limit
    container = k8s.client.V1Container(
        name="runner",
        image=image,
        command=[command, "script"],
        volume_mounts=[script_volume_mount],
        working_dir="/work",
        env=env,
        resources=k8s.client.V1ResourceRequirements(
            requests={"cpu": "100m", "memory": "256Mi"},
            limits=limits,
        ),
        security_context=k8s.client.V1SecurityContext(
            allow_privilege_escalation=False,
            capabilities=k8s.client.V1Capabilities(drop=["ALL"]),
            seccomp_profile=k8s.client.V1SeccompProfile(type="RuntimeDefault"),
        ),
    )
    template = k8s.client.V1PodTemplateSpec(
        metadata=k8s.client.V1ObjectMeta(
            labels={"app": "waldur-marketplace-script-job"}
        ),
        spec=k8s.client.V1PodSpec(
            restart_policy="Never",
            containers=[container],
            volumes=[script_volume],
            # The script has no business with the Kubernetes API, and the
            # namespace's default service account may carry rights to it.
            automount_service_account_token=False,
            # Nor with the addresses of the namespace's other Services.
            enable_service_links=False,
        ),
    )
    spec = k8s.client.V1JobSpec(
        template=template,
        backoff_limit=0,  # Do not retry the job in case of failure
        active_deadline_seconds=script_settings.k8s_job_timeout,
    )
    return spec


def execute_script_in_k8s(image, command, src, dry_run=False, **kwargs):
    """
    This function expects that Kubernetes config file located in path
    from the K8S_CONFIG_PATH setting
    """
    env = kwargs["environment"]
    # Named per run, not after ORDER_UUID: a provider can set that variable
    # through environ and so name the objects of another run, which this
    # run's cleanup would then delete.
    run_id = os.urandom(16).hex()
    job_name = f"job-{run_id}"
    config_map_name = f"script-{run_id}"
    volume_name = f"volume-{run_id}"

    script_settings = ScriptSettings.load()
    k8s_backend = kubernetes_backend.KubernetesBackend(
        kubeconfig_file_path=script_settings.k8s_config_path
    )

    config_map_data = {"script": src}
    k8s_backend.create_k8s_config_map(
        config_map_name,
        script_settings.k8s_namespace,
        config_map_data,
        labels=WALDUR_K8S_LABELS,
    )

    job_spec = construct_k8s_job_spec(image, command, volume_name, config_map_name, env)
    k8s_backend.create_k8s_job(
        job_name, script_settings.k8s_namespace, job_spec, labels=WALDUR_K8S_LABELS
    )

    try:
        job_succeeded = k8s_backend.wait_for_k8s_job_completion(
            job_name,
            script_settings.k8s_namespace,
            timeout=script_settings.k8s_job_timeout,
        )
        pod_log = k8s_backend.get_k8s_job_result(
            job_name, script_settings.k8s_namespace
        )
    finally:
        try:
            k8s_backend.delete_job_from_k8s(job_name, script_settings.k8s_namespace)
        except Exception:
            logger.exception(
                "Failed to delete Kubernetes Job %s during cleanup", job_name
            )
        try:
            k8s_backend.delete_config_map_from_k8s(
                config_map_name, script_settings.k8s_namespace
            )
        except Exception:
            logger.exception(
                "Failed to delete Kubernetes ConfigMap %s during cleanup",
                config_map_name,
            )

    if not job_succeeded and not dry_run:
        raise JobFailedException(pod_log)
    return pod_log


REDACTED = "[redacted]"
# Shorter values are left as they are: replacing them would mangle ordinary
# words in the output.
MIN_REDACTED_LENGTH = 8


def environ_secrets(options: ScriptSecretOptions | Mapping[str, Any]) -> list[str]:
    """The values of an offering's ``environ`` to keep out of what users see,
    longest first so that a value containing another is replaced whole.

    Each value is taken as the script receives it (JSON for a dict or list),
    and also as it appears in a Docker error, which quotes the script's
    stderr as a bytes literal with backslashes and quotes escaped.
    """
    secret_options = (
        options
        if isinstance(options, ScriptSecretOptions)
        else ScriptSecretOptions.from_dict(options)
    )
    values = set()
    for env in secret_options.environ:
        values.add(env.value)
        values.add(repr(env.value.encode("utf-8"))[2:-1])
    return sorted(
        (value for value in values if len(value) >= MIN_REDACTED_LENGTH),
        key=len,
        reverse=True,
    )


def redact(text, secrets):
    if not text:
        return text
    for secret in secrets:
        text = text.replace(secret, REDACTED)
    return text


def redact_data(value, secrets):
    """``redact`` applied to every string in decoded JSON data."""
    if isinstance(value, str):
        return redact(value, secrets)
    if isinstance(value, dict):
        return {key: redact_data(item, secrets) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_data(item, secrets) for item in value]
    return value


def execute_script(image, command, src, dry_run=False, **kwargs):
    script_settings = ScriptSettings.load()
    if script_settings.script_run_mode == DeploymentOptions.DOCKER:
        return execute_script_in_docker(image, command, src, **kwargs)
    if script_settings.script_run_mode == DeploymentOptions.KUBERNETES:
        return execute_script_in_k8s(image, command, src, dry_run=dry_run, **kwargs)


class ContainerExecutorMixin:
    """Mixin to execute scripts in containers for marketplace script processing."""

    if TYPE_CHECKING:
        order: Order  # Set by the processor, or by the caller of a dry run.

    hook_type: str

    def send_request(self, user, resource=None, dry_run=False):
        from kubernetes.client.rest import ApiException

        options = ScriptSecretOptions.of(self.order.offering)

        serializer = serializers.OrderSerializer(instance=self.order)
        input_parameters = dict(
            serializer.data
        )  # drop the self-reference to serializer by converting to dict
        environment = {
            key.upper(): input_parameters[key] for key in input_parameters.keys()
        }
        # update environment with offering-specific parameters
        environment.update(options.as_env_dict())

        language = options.require_language()
        runner = ScriptSettings.load().docker_images[language]
        image = runner["image"]
        command = runner["command"]

        logger.debug(
            "About to execute marketplace script via Docker. "
            "Hook type is %s. Order ID is %s.",
            self.hook_type,
            self.order.id,
        )

        # What a script prints, and the errors its run raises, reach the
        # consumer through the order; the offering's environ values must not.
        # Only the stored and shown copies are redacted: the output returned
        # for parsing stays as printed, or a backend_id that merely contains
        # an environ value would be stored mangled. The original exceptions
        # are not chained (``from None``) and not logged with their traceback,
        # since both carry the unredacted text.
        secrets = environ_secrets(options)
        src = options.hook_script(self.hook_type)
        if src is None:
            raise KeyError(self.hook_type)
        try:
            environment = {
                key: json.dumps(value) if isinstance(value, dict | list) else str(value)
                for key, value in environment.items()
            }
            output = execute_script(
                image=image,
                command=command,
                src=src,
                dry_run=dry_run,
                environment=environment,
            )
            if dry_run:
                return redact(output, secrets)
            self.order.output = redact(output, secrets)
            self.order.save(update_fields=["output"])

        except (ContainerError, JobFailedException) as exc:
            message = redact(str(exc), secrets)
            self.order.output = message
            self.order.save(update_fields=["output"])
            logger.error(
                "Unable to execute marketplace script. "
                "Hook type is %s. Order ID is %s. %s",
                self.hook_type,
                self.order.id,
                message,
            )
            if isinstance(exc, JobFailedException):
                raise JobFailedException(message) from None
            raise rf_serializers.ValidationError(message) from None

        except (DockerException, ApiException, KubernetesException) as exc:
            message = redact(str(exc), secrets)
            logger.error(
                "Unable to execute marketplace script. "
                "Hook type is %s. Order ID is %s. %s",
                self.hook_type,
                self.order.id,
                message,
            )
            raise rf_serializers.ValidationError(message) from None

        logger.debug(
            "Successfully executed marketplace script via Docker."
            "Hook type is %s. Order ID is %s.",
            self.hook_type,
            self.order.id,
        )
        return output

    def validate_order(self, request):
        options = ScriptSecretOptions.of(self.order.offering)
        src = options.hook_script(self.hook_type)
        if src is None:
            raise rf_serializers.ValidationError("Script is not defined.")

        command = ScriptSettings.load().docker_images.get(options.language)
        if not command:
            raise rf_serializers.ValidationError("Docker image is not allowed.")

        if len(src.encode("utf-8")) > 1024 * 1024:
            raise rf_serializers.ValidationError(
                "The length of script is more than 1 MB."
            )
