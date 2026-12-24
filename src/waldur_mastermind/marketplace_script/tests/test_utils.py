import io
import tarfile
from unittest.mock import MagicMock, patch

from django.test import TestCase
from docker.errors import ContainerError, DockerException, ImageNotFound

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_kubernetes.exceptions import KubernetesException
from waldur_mastermind.marketplace_script.utils import (
    execute_script_in_docker,
    execute_script_in_k8s,
)

from . import fixtures


@patch("waldur_mastermind.marketplace_script.utils.check_docker_socket_access")
@patch("waldur_mastermind.marketplace_script.utils.docker")
class ExecuteScriptInDockerTest(TestCase):
    def test_container_gets_only_its_own_script(self, mock_docker, mock_access):
        container = fixtures.mock_docker_run(mock_docker, b"done\n")
        output = execute_script_in_docker(
            "python:3.12-alpine", "python", "print('done')", environment={"A": "1"}
        )
        self.assertEqual(output, "done\n")
        create_kwargs = mock_docker.DockerClient().containers.create.call_args.kwargs
        self.assertNotIn("volumes", create_kwargs)
        self.assertNotIn("mounts", create_kwargs)
        self.assertEqual(create_kwargs["command"], ["python", "script"])
        self.assertEqual(create_kwargs["working_dir"], "/work")
        path, data = container.put_archive.call_args.args
        self.assertEqual(path, "/")
        with tarfile.open(fileobj=io.BytesIO(data)) as archive:
            self.assertEqual(archive.getnames(), ["work", "work/script"])
            script = archive.getmember("work/script")
            self.assertEqual(script.mode, 0o444)
            self.assertEqual(
                present(archive.extractfile(script)).read(), b"print('done')"
            )
        container.start.assert_called_once()
        container.remove.assert_called_once_with(force=True)

    def test_failed_script_raises_with_stderr_and_is_removed(
        self, mock_docker, mock_access
    ):
        container = fixtures.mock_docker_run(
            mock_docker, b"progress\n", exit_status=2, stderr=b"boom\n"
        )
        with self.assertRaises(ContainerError) as raised:
            execute_script_in_docker("python:3.12-alpine", "python", "x")
        self.assertEqual(raised.exception.exit_status, 2)
        self.assertEqual(raised.exception.stderr, b"boom\n")
        container.remove.assert_called_once_with(force=True)

    def test_container_is_removed_when_start_fails(self, mock_docker, mock_access):
        container = fixtures.mock_docker_run(mock_docker)
        container.start.side_effect = DockerException("cannot start")
        with self.assertRaises(DockerException):
            execute_script_in_docker("python:3.12-alpine", "python", "x")
        container.remove.assert_called_once_with(force=True)

    def test_failed_removal_does_not_hide_the_output(self, mock_docker, mock_access):
        container = fixtures.mock_docker_run(mock_docker, b"ok\n")
        container.remove.side_effect = DockerException("already gone")
        self.assertEqual(
            execute_script_in_docker("python:3.12-alpine", "python", "x"), "ok\n"
        )

    @override_config(
        DOCKER_RUN_OPTIONS={
            "mem_limit": "512m",
            "remove": True,
            "auto_remove": True,
            "detach": False,
        }
    )
    def test_run_only_options_are_dropped(self, mock_docker, mock_access):
        fixtures.mock_docker_run(mock_docker, b"ok\n")
        execute_script_in_docker("python:3.12-alpine", "python", "x")
        create_kwargs = mock_docker.DockerClient().containers.create.call_args.kwargs
        self.assertEqual(create_kwargs["mem_limit"], "512m")
        for key in ("remove", "auto_remove", "detach"):
            self.assertNotIn(key, create_kwargs)

    def test_missing_image_is_pulled(self, mock_docker, mock_access):
        fixtures.mock_docker_run(mock_docker, b"ok\n")
        create = mock_docker.DockerClient().containers.create
        container = create.return_value
        create.side_effect = [ImageNotFound("missing"), container]
        self.assertEqual(
            execute_script_in_docker("python:3.12-alpine", "python", "x"), "ok\n"
        )
        mock_docker.DockerClient().images.pull.assert_called_once_with(
            "python:3.12-alpine", platform=None
        )


class ExecuteScriptInK8sCleanupTest(TestCase):
    """Tests that cleanup (delete job/configmap) always runs even when wait raises."""

    def _make_k8s_backend(self):
        backend = MagicMock()
        backend.create_k8s_config_map.return_value = None
        backend.create_k8s_job.return_value = None
        return backend

    @patch("waldur_mastermind.marketplace_script.utils.kubernetes_backend")
    @patch("waldur_mastermind.marketplace_script.utils.config")
    def test_cleanup_runs_when_wait_raises(self, mock_config, mock_kb_module):
        mock_config.K8S_CONFIG_PATH = "/fake/kubeconfig"
        mock_config.K8S_NAMESPACE = "test-namespace"
        mock_config.K8S_JOB_TIMEOUT = 600

        mock_backend = self._make_k8s_backend()
        mock_backend.wait_for_k8s_job_completion.side_effect = KubernetesException(
            "Job timed out"
        )
        mock_kb_module.KubernetesBackend.return_value = mock_backend

        environment = {"ORDER_UUID": "test-order-uuid-abc12345"}

        with self.assertRaises(KubernetesException):
            execute_script_in_k8s(
                image="python:3.11",
                command="python",
                src="print('hello')",
                dry_run=False,
                environment=environment,
            )

        job_name = mock_backend.create_k8s_job.call_args.args[0]
        config_map_name = mock_backend.create_k8s_config_map.call_args.args[0]
        # Named per run, not after the ORDER_UUID a provider can set.
        self.assertNotIn("test-order-uuid", job_name)
        self.assertNotIn("test-order-uuid", config_map_name)
        mock_backend.delete_job_from_k8s.assert_called_once_with(
            job_name, "test-namespace"
        )
        mock_backend.delete_config_map_from_k8s.assert_called_once_with(
            config_map_name, "test-namespace"
        )
