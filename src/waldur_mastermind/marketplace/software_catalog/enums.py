from django.db import models
from django.utils.translation import gettext_lazy as _


class SoftwareCatalogTypes(models.TextChoices):
    BINARY_RUNTIME = "binary_runtime", _("Binary Runtime (EESSI)")
    SOURCE_PACKAGE = "source_package", _("Source Package (Spack)")
    PACKAGE_MANAGER = "package_manager", _("Package Manager (conda, pip)")
