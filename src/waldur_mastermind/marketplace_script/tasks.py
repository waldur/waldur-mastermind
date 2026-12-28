import base64
import datetime
import json
import logging
import uuid
from typing import Any, cast

from celery import shared_task
from django.utils import timezone

from waldur_core.core.utils import get_fake_context, get_system_robot
from waldur_core.structure import models as structure_models
from waldur_kubernetes import backend as kubernetes_backend
from waldur_kubernetes.exceptions import KubernetesException
from waldur_mastermind.marketplace.enums import SCRIPT_OFFERING, ResourceStates
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import (
    serializers as resources_serializers,
)
from waldur_mastermind.marketplace.resources import services as resources_services
from waldur_mastermind.marketplace.usage import serializers as usage_serializers
from waldur_mastermind.marketplace_script import models as marketplace_script_models
from waldur_mastermind.marketplace_script import serializers, utils
from waldur_mastermind.marketplace_script.options import ScriptSecretOptions
from waldur_mastermind.marketplace_script.settings_groups import ScriptSettings
from waldur_mastermind.marketplace_script.utils import (
    WALDUR_K8S_LABELS,
    DeploymentOptions,
)

logger = logging.getLogger(__name__)


@shared_task(name="waldur_marketplace_script.pull_resources")
def pull_resources():
    """Pull resources from marketplace script offerings by executing configured pull scripts."""
    for resource in resources_models.Resource.objects.filter(
        offering__type=SCRIPT_OFFERING,
        offering__secret_options__has_key="pull",
        state__in=[ResourceStates.OK, ResourceStates.ERRED],
    ):
        pull_resource.delay(resource.id)


@shared_task
def pull_resource(resource_id):
    resource = resources_models.Resource.objects.get(id=resource_id)

    # We use secret_options the same like in ContainerExecutorMixin.send_request
    options = ScriptSecretOptions.of(resource.offering)
    if options.pull is None:
        logger.debug("Missing pull script, skipping")
        return
    serializer = serializers.ResourceSerializer(instance=resource)
    environment = {
        key.upper(): json.dumps(value) if isinstance(value, dict | list) else str(value)
        for key, value in dict(serializer.data).items()
    }
    # Scripts receive ORDER_UUID as for an order; a pull has none, so the run gets one
    environment["ORDER_UUID"] = f"{resource.uuid}-{uuid.uuid4().hex[:8]}"
    environment.update(options.as_env_dict())

    language = options.require_language()
    runner = ScriptSettings.load().docker_images[language]
    image = runner["image"]
    command = runner["command"]

    try:
        output = utils.execute_script(
            image=image, command=command, src=options.pull, environment=environment
        )
        if output:
            last_line = output.splitlines()[-1]
            decoded_metadata = base64.b64decode(last_line)
            updated_values = json.loads(decoded_metadata)
            context = get_fake_context(user=get_system_robot())
            if "usages" in updated_values.keys():
                new_usages = updated_values["usages"]
                rpp = resources_models.ResourcePlanPeriod.objects.get(
                    resource=resource, plan=resource.plan
                ).uuid
                usage_serializer = usage_serializers.ComponentUsageCreateSerializer(
                    data={"usages": new_usages, "plan_period": rpp}, context=context
                )
                if usage_serializer.is_valid():
                    usage_serializer.save()
                else:
                    logger.error(
                        f"Validation failed when processing reported usage for {resource},"
                        f" usage values {new_usages}, validation errors: {usage_serializer.errors}"
                    )
            if "report" in updated_values.keys():
                # Shown to the consumer, so kept free of environ values.
                new_report = utils.redact_data(
                    updated_values["report"], utils.environ_secrets(options)
                )
                report_serializer = resources_serializers.ResourceReportSerializer(
                    data={"report": new_report}, context=context
                )
                if report_serializer.is_valid():
                    resources_services.sync_resource_from_backend(
                        resource=resource,
                        report=report_serializer.validated_data["report"],
                    )
                else:
                    logger.error(
                        f"Validation failed when processing report for {resource},"
                        f"{new_report}, validation errors: {report_serializer.errors}"
                    )
    except Exception as e:
        error_text = utils.redact(str(e), utils.environ_secrets(options))
        values: dict[str, Any] = {"state": ResourceStates.ERRED}
        if error_text:
            values["error_message"] = error_text.splitlines()[0]
            values["error_traceback"] = error_text
        resources_services.sync_resource_from_backend(resource=resource, **values)
    else:
        if resource.state != ResourceStates.OK:
            resources_services.sync_resource_from_backend(
                resource=resource,
                state=ResourceStates.OK,
                error_message="",
                error_traceback="",
            )


@shared_task
def dry_run_executor(dry_run_id):
    dry_run = marketplace_script_models.DryRun.objects.get(id=dry_run_id)
    dry_run.set_state_executing()
    dry_run.save()
    # Created with an order, which goes away only with the project deleted below.
    order = cast(orders_models.Order, dry_run.order)
    executor = utils.ContainerExecutorMixin()
    executor.order = order
    executor.hook_type = dry_run.order_type
    try:
        dry_run.output = executor.send_request(order.created_by, dry_run=True)
    except Exception as exc:
        logger.error("An unexpected error occurred while executing dry run: %s", exc)
        raise
    finally:
        dry_run.save()
        structure_models.Project.objects.filter(id=order.project.id).delete()


@shared_task(name="waldur_marketplace_script.remove_old_dry_runs")
def remove_old_dry_runs():
    """Remove old dry run records that are older than one day."""
    marketplace_script_models.DryRun.objects.filter(
        state=marketplace_script_models.DryRun.States.DONE,
        created__lt=timezone.now() - datetime.timedelta(days=1),
    ).delete()


@shared_task
def resource_options_have_been_changed(resource_id, options_old):
    resource = resources_models.Resource.objects.get(id=resource_id)

    options = ScriptSecretOptions.of(resource.offering)
    if options.resource_options_handler is None:
        logger.debug("Missing resource options handler script, skipping")
        return
    serializer = serializers.ResourceSerializer(instance=resource)
    environment = {
        key.upper(): json.dumps(value) if isinstance(value, dict | list) else str(value)
        for key, value in dict(serializer.data).items()
    }
    # Scripts receive ORDER_UUID as for an order; an options change has none
    environment["ORDER_UUID"] = f"{resource.uuid}-{uuid.uuid4().hex[:8]}"
    environment.update(options.as_env_dict())
    # Encoded like the serializer values above: a raw dict would reach the
    # script as a Python repr, which json.loads() cannot read.
    environment["RESOURCE_OPTIONS_OLD"] = json.dumps(options_old)
    environment["RESOURCE_OPTIONS"] = json.dumps(resource.options)

    language = options.require_language()
    runner = ScriptSettings.load().docker_images[language]
    image = runner["image"]
    command = runner["command"]

    try:
        utils.execute_script(
            image=image,
            command=command,
            src=options.resource_options_handler,
            environment=environment,
        )
    except Exception as e:
        error_text = utils.redact(str(e), utils.environ_secrets(options))
        values: dict[str, Any] = {"state": ResourceStates.ERRED}
        if error_text:
            values["error_message"] = error_text.splitlines()[0]
            values["error_traceback"] = error_text
        resources_services.sync_resource_from_backend(resource=resource, **values)
    else:
        if resource.state != ResourceStates.OK:
            resources_services.sync_resource_from_backend(
                resource=resource,
                state=ResourceStates.OK,
                error_message="",
                error_traceback="",
            )


WALDUR_K8S_LABEL_SELECTOR = ",".join(f"{k}={v}" for k, v in WALDUR_K8S_LABELS.items())


@shared_task(name="waldur_marketplace_script.cleanup_orphaned_k8s_resources")
def cleanup_orphaned_k8s_resources():
    """Remove orphaned Kubernetes Jobs and ConfigMaps created by Waldur that are older than 1 hour."""
    script_settings = ScriptSettings.load()
    if script_settings.script_run_mode != DeploymentOptions.KUBERNETES:
        logger.debug(
            "SCRIPT_RUN_MODE is not kubernetes, skipping orphaned K8s resource cleanup"
        )
        return

    try:
        k8s_backend = kubernetes_backend.KubernetesBackend(
            kubeconfig_file_path=script_settings.k8s_config_path
        )
    except KubernetesException:
        logger.warning(
            "Failed to initialize Kubernetes backend, skipping orphaned K8s resource cleanup",
            exc_info=True,
        )
        return

    namespace = script_settings.k8s_namespace
    cutoff = timezone.now() - datetime.timedelta(hours=1)

    try:
        jobs = k8s_backend.list_k8s_jobs(
            namespace, label_selector=WALDUR_K8S_LABEL_SELECTOR
        )
    except KubernetesException:
        logger.warning(
            "Failed to list Kubernetes Jobs for orphan cleanup", exc_info=True
        )
        jobs = []

    for job in jobs:
        if job.metadata.creation_timestamp and job.metadata.creation_timestamp < cutoff:
            try:
                k8s_backend.delete_job_from_k8s(job.metadata.name, namespace)
                logger.info(
                    "Deleted orphaned Kubernetes Job %s (created at %s)",
                    job.metadata.name,
                    job.metadata.creation_timestamp,
                )
            except KubernetesException:
                logger.exception(
                    "Failed to delete orphaned Kubernetes Job %s", job.metadata.name
                )

    try:
        config_maps = k8s_backend.list_k8s_config_maps(
            namespace, label_selector=WALDUR_K8S_LABEL_SELECTOR
        )
    except KubernetesException:
        logger.warning(
            "Failed to list Kubernetes ConfigMaps for orphan cleanup", exc_info=True
        )
        config_maps = []

    for cm in config_maps:
        if cm.metadata.creation_timestamp and cm.metadata.creation_timestamp < cutoff:
            try:
                k8s_backend.delete_config_map_from_k8s(cm.metadata.name, namespace)
                logger.info(
                    "Deleted orphaned Kubernetes ConfigMap %s (created at %s)",
                    cm.metadata.name,
                    cm.metadata.creation_timestamp,
                )
            except KubernetesException:
                logger.exception(
                    "Failed to delete orphaned Kubernetes ConfigMap %s",
                    cm.metadata.name,
                )
