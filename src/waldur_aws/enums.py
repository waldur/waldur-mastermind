from django.db import models
from django.utils.translation import gettext_lazy as _


class VolumeTypes(models.TextChoices):
    GP2 = "gp2", _("General Purpose SSD")
    IO1 = "io1", _("Provisioned IOPS SSD")
    STANDARD = "standard", _("Magnetic volumes")
