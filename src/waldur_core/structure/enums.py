from django.db import models
from django.utils.translation import gettext_lazy as _


class ProjectKind(models.TextChoices):
    DEFAULT = "default", _("Default")
    COURSE = "course", _("Course")
    PUBLIC = "public", _("Public")


class Weekdays(models.TextChoices):
    """Day names, not numbers: a runtime setting with choices stores a text, and the
    project digest already numbers its weekdays from Sunday."""

    MONDAY = "monday", "Monday"
    TUESDAY = "tuesday", "Tuesday"
    WEDNESDAY = "wednesday", "Wednesday"
    THURSDAY = "thursday", "Thursday"
    FRIDAY = "friday", "Friday"
    SATURDAY = "saturday", "Saturday"
    SUNDAY = "sunday", "Sunday"


class SshKeyTypes(models.TextChoices):
    """The SSH key types a deployment can allow."""

    ED25519 = "ssh-ed25519", "ssh-ed25519"
    ECDSA_NISTP256 = "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp256"
    ECDSA_NISTP384 = "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp384"
    ECDSA_NISTP521 = "ecdsa-sha2-nistp521", "ecdsa-sha2-nistp521"
    RSA = "ssh-rsa", "ssh-rsa"
    SK_ED25519 = "sk-ssh-ed25519@openssh.com", "sk-ssh-ed25519@openssh.com"
    SK_ECDSA_NISTP256 = (
        "sk-ecdsa-sha2-nistp256@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    )
