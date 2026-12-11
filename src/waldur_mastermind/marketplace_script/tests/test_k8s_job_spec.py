from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_mastermind.marketplace_script.utils import construct_k8s_job_spec


def build_container():
    spec = construct_k8s_job_spec(
        "python:3.12-alpine", "python", "volume-x", "script-x", {"A": "1"}
    )
    return spec.template.spec.containers[0]


class ConstructK8sJobSpecTest(TestCase):
    def setUp(self):
        spec = construct_k8s_job_spec(
            "python:3.12-alpine", "python", "volume-x", "script-x", {"A": "1"}
        )
        self.pod = spec.template.spec
        self.container = self.pod.containers[0]

    def test_service_account_token_is_not_mounted(self):
        self.assertIs(self.pod.automount_service_account_token, False)

    def test_service_links_are_not_injected(self):
        self.assertIs(self.pod.enable_service_links, False)

    def test_container_cannot_gain_privileges(self):
        context = self.container.security_context
        self.assertIs(context.allow_privilege_escalation, False)
        self.assertEqual(context.capabilities.drop, ["ALL"])
        self.assertEqual(context.seccomp_profile.type, "RuntimeDefault")

    def test_resources_are_set_on_the_container(self):
        self.assertEqual(
            self.container.resources.limits,
            {"cpu": "500m", "memory": "512Mi", "ephemeral-storage": "1Gi"},
        )
        self.assertEqual(
            self.container.resources.requests, {"cpu": "100m", "memory": "256Mi"}
        )
        self.assertIsNone(self.pod.resources)

    @override_config(K8S_JOB_EPHEMERAL_STORAGE_LIMIT="5Gi")
    def test_ephemeral_storage_limit_is_configurable(self):
        limits = build_container().resources.limits
        self.assertEqual(limits["ephemeral-storage"], "5Gi")

    @override_config(K8S_JOB_EPHEMERAL_STORAGE_LIMIT="")
    def test_empty_ephemeral_storage_limit_sets_none(self):
        limits = build_container().resources.limits
        self.assertNotIn("ephemeral-storage", limits)
