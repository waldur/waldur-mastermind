from django.db import models


class DeploymentOptions(models.TextChoices):
    """Where the jobs of script offerings run."""

    DOCKER = "docker", "Docker"
    KUBERNETES = "k8s", "Kubernetes"
