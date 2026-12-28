from django.db import models


class PolicyActionTypes:
    IMMEDIATE = "immediate"  # one time action
    THRESHOLD = "threshold"


class SlurmLimitTypes(models.TextChoices):
    """The TRES limit a SLURM policy's periodic sync writes."""

    GRP_TRES_MINS = "GrpTRESMins", "Group TRES Minutes"
    MAX_TRES_MINS = "MaxTRESMins", "Max TRES Minutes"
    GRP_TRES = "GrpTRES", "Group TRES (concurrent)"
    # The periodic sync tracks usage, carryover, fairshare and QoS actions but
    # writes no TRES limit. A limit the site agent writes when a resource is
    # created or its limits change stays on the account, without grace or
    # carryover.
    NONE = "none", "None (policy sets no limit)"
